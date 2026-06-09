"""
虚拟高通量筛选服务 v2.2
"""
import asyncio
from typing import Optional, Callable
from loguru import logger

import numpy as np

from services.mol_service import mol_service
from services.ai_service import ai_service
from ml_models.chemprop_predictor import ChempropPredictor
from ml_models.unimol_features import unimol_extractor
from config import VHTS_MAX_MOLECULES

_predictors: dict[str, ChempropPredictor] = {}


def _get_predictor(polymerization_type: str) -> ChempropPredictor:
    key = f"vhts_{polymerization_type}"
    if key not in _predictors:
        _predictors[key] = ChempropPredictor(model_name=key)
    return _predictors[key]


class VHTSService:

    async def run_screening(
        self,
        scaffold_smiles:     str,
        substituent_map:     dict,
        polymerization_type: str = "ethylene",
        top_k:               int = 10,
        enable_ai_analysis:  bool = True,
        progress_callback:   Optional[Callable] = None,
    ) -> dict:
        # ── 阶段1：枚举 ──────────────────────────────────────────
        await self._progress(progress_callback, "enumeration", 0.0, "正在枚举取代基组合...")

        molecules = await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: mol_service.enumerate_substituents(
                scaffold_smiles, substituent_map, max_total=VHTS_MAX_MOLECULES,
            )
        )

        if not molecules:
            logger.warning("[VHTS] 枚举结果为空")
            return {"candidates": [], "total": 0, "model_version": "none",
                    "ai_analysis": "", "ai_thinking": "", "ai_engine": ""}

        total = len(molecules)
        logger.info(f"[VHTS] 枚举完成: {total} 个分子")
        await self._progress(progress_callback, "enumeration", 0.15,
                             f"枚举完成，共 {total} 个候选分子")

        # ── 阶段2：3D 特征 ────────────────────────────────────────
        await self._progress(progress_callback, "feature", 0.15,
                             "提取分子 3D 特征（Uni-Mol / RDKit）...")
        smiles_list = [m["smiles"] for m in molecules]
        features_3d = await asyncio.get_event_loop().run_in_executor(
            None, lambda: unimol_extractor.extract_batch(smiles_list)
        )
        logger.info(f"[VHTS] 3D 特征: shape={features_3d.shape}")
        await self._progress(progress_callback, "feature", 0.45, "特征提取完成")

        # ── 阶段3：ML 预测 ────────────────────────────────────────
        await self._progress(progress_callback, "prediction", 0.45, "ML 模型预测活性...")
        predictor = _get_predictor(polymerization_type)
        activity_scores = await asyncio.get_event_loop().run_in_executor(
            None, lambda: predictor.predict(smiles_list)
        )
        logger.info(f"[VHTS] 预测完成: {len(activity_scores)} 个")
        await self._progress(progress_callback, "prediction", 0.70, "预测完成，排序中...")

        # ── 阶段4：排名 ───────────────────────────────────────────
        candidates = []
        for i, mol in enumerate(molecules):
            score = activity_scores[i] if i < len(activity_scores) else 0.5
            pdi   = await asyncio.get_event_loop().run_in_executor(
                None, lambda s=mol["smiles"]: self._estimate_pdi(s)
            )
            candidates.append({
                "smiles":             mol["smiles"],
                "formula":            mol.get("formula", ""),
                "substituents":       mol["substituents"],
                "predicted_activity": round(float(score), 4),
                "predicted_pdi":      round(pdi, 3),
                "predicted_score":    round(float(score), 4),
                "predicted_rank":     0,
            })

        candidates.sort(key=lambda x: x["predicted_score"], reverse=True)
        for rank, c in enumerate(candidates):
            c["predicted_rank"] = rank + 1

        top_candidates = candidates[:top_k]
        await self._progress(progress_callback, "ranking", 0.75,
                             f"排名完成，Top {top_k} 已确定")

        # ── 阶段5：AI 解读（可选，非流式）────────────────────────
        ai_analysis = ""
        ai_thinking = ""
        ai_engine   = ""

        if enable_ai_analysis:
            await self._progress(progress_callback, "ai_analysis", 0.75,
                                 f"AI 正在深度解读（{ai_service.engine}）...")
            try:
                ai_result = await self._ai_interpret(
                    scaffold_smiles, substituent_map, polymerization_type,
                    top_candidates, total, predictor.model_type,
                )
                ai_analysis = ai_result.get("response", "")
                ai_thinking = ai_result.get("thinking", "")
                ai_engine   = ai_result.get("engine", "")
            except Exception as e:
                logger.warning(f"[VHTS] AI 解读失败: {e}")
                ai_analysis = f"AI 解读服务暂不可用: {e}"

        await self._progress(progress_callback, "done", 1.0,
                             f"筛选完成，Top {top_k} 已生成")

        return {
            "candidates":    top_candidates,
            "total":         total,
            "model_version": predictor.model_type,
            "ai_analysis":   ai_analysis,
            "ai_thinking":   ai_thinking,
            "ai_engine":     ai_engine,
        }

    # ── 非流式 AI 解读 ────────────────────────────────────────────
    async def _ai_interpret(
        self,
        scaffold_smiles:     str,
        substituent_map:     dict,
        polymerization_type: str,
        top_candidates:      list[dict],
        total:               int,
        model_version:       str,
    ) -> dict:
        system_prompt, user_prompt = self._build_ai_prompt(
            scaffold_smiles, substituent_map, polymerization_type,
            top_candidates, total, model_version,
        )
        return await ai_service.generate(user_prompt, system_prompt, temperature=0.2)

    # ── 流式 AI 解读（供路由层 SSE 使用）─────────────────────────
    async def stream_ai_interpret(
        self,
        scaffold_smiles:     str,
        substituent_map:     dict,
        polymerization_type: str,
        top_candidates:      list[dict],
        total:               int,
        model_version:       str,
    ):
        system_prompt, user_prompt = self._build_ai_prompt(
            scaffold_smiles, substituent_map, polymerization_type,
            top_candidates, total, model_version,
        )
        async for token in ai_service.generate_stream(
            user_prompt, system_prompt, temperature=0.2
        ):
            yield token

    # ── 共用 Prompt 构建 ──────────────────────────────────────────
    @staticmethod
    def _build_ai_prompt(
            scaffold_smiles, substituent_map, polymerization_type,
            top_candidates, total, model_version,
    ) -> tuple[str, str]:
        top5 = top_candidates[:5]

        # 构建 Top-5 数据表
        table = "| 排名 | 取代基组合 | 预测活性 | 预测PDI | 综合评分 |\n"
        table += "|------|-----------|---------|--------|--------|\n"
        for c in top5:
            subs = " / ".join(f"{k}={v}" for k, v in c["substituents"].items())
            table += (
                f"| **#{c['predicted_rank']}** | `{subs}` | "
                f"{c['predicted_activity']:.4f} | {c['predicted_pdi']:.3f} | "
                f"**{c['predicted_score']:.4f}** |\n"
            )

        # 取代基贡献预分析
        sub_stats = []
        for key, vals in substituent_map.items():
            groups: dict[str, list] = {}
            for cand in top_candidates:
                v = cand["substituents"].get(key, "?")
                groups.setdefault(v, []).append(cand["predicted_score"])
            ranked = sorted(groups.items(),
                            key=lambda x: sum(x[1]) / len(x[1]), reverse=True)
            if ranked:
                best_val, best_scores = ranked[0]
                best_avg = sum(best_scores) / len(best_scores)
                sub_stats.append(
                    f"**{key}** 位：Top-K 中最优取代基为 `{best_val}`"
                    f"（均分 {best_avg:.4f}，出现 {len(best_scores)} 次）"
                )

        r_summary = "、".join(
            f"{k}: [{', '.join(str(v) for v in vals[:6])}{'…' if len(vals) > 6 else ''}]"
            for k, vals in substituent_map.items()
        )

        system = (
            "你是烯烃聚合催化剂领域的计算化学专家，专注于茂金属和后过渡金属催化体系。\n"
            "请基于虚拟高通量筛选数据，提供专业的结构-活性关系分析报告。\n\n"
            "格式规范：\n"
            "- 用 `## 标题` 作为主节（将被渲染为带红色竖线的标题块）\n"
            "- 用 `### 子标题` 作为小节\n"
            "- 关键数值/结论用 **加粗**\n"
            "- 化学结构/SMILES 用 `代码格式`\n"
            "- 需要对比多个候选时使用 Markdown 表格\n"
            "- 每节直接给出结论，不要重复输入数据"
        )

        user = f"""## 筛选任务数据

    - **母体骨架**: `{scaffold_smiles}`
    - **取代基库**: {r_summary}
    - **聚合类型**: {polymerization_type}
    - **总筛选量**: {total} 个 | **预测模型**: {model_version}

    ### Top-5 候选分子

    {table}
    ### 取代基初步趋势（基于 Top-{len(top_candidates)}）

    {"  ".join("- " + s for s in sub_stats) if sub_stats else "暂无数据"}

    ---

    请按以下节结构输出分析（**不要重复上方数据表格**，直接分析）：

    ## 结构-活性关系（SAR）

    分析各取代基位点的电子效应（供/吸电子）和空间效应对催化活性的影响。指出 Top-3 候选的共同结构特征，解释为何这些取代基组合活性突出。

    ## PDI 控制机理

    解释 Top-5 中 PDI 预测值差异的结构成因（活性聚合 vs 链转移/链终止竞争），分析哪种取代基组合有利于窄分布聚合物生成。

    ## 候选分子优先级与合成建议

    给出推荐优先合成的 **2–3 个具体候选**，用表格列出 SMILES、选择理由、合成难度评估，并注明最需实验验证的结构-活性假设。

    ## 实验验证方案

    针对推荐候选，给出量化条件建议：温度范围（°C）、Al:M 摩尔比、溶剂体系、反应时间，以及关键表征项目（NMR/GPC/DSC 重点关注点）。

    ## 取代基扩展方向

    基于当前 SAR 结论，建议下一轮筛选应引入的新取代基类型（列举 3–5 个具体 SMILES 示例），并预测其活性/PDI 趋势。"""

        return system, user
    # ── PDI 估算 ──────────────────────────────────────────────────
    def _estimate_pdi(self, smiles: str) -> float:
        try:
            from rdkit import Chem
            mol = Chem.MolFromSmiles(smiles)
            if mol is None:
                return 2.0
            atoms = {a.GetSymbol() for a in mol.GetAtoms()}
            if "Zr" in atoms or "Hf" in atoms:
                return round(np.random.uniform(1.05, 1.15), 2)
            if "Ti" in atoms:
                return round(np.random.uniform(1.10, 1.80), 2)
            if "Ni" in atoms or "Pd" in atoms:
                return round(np.random.uniform(1.20, 1.60), 2)
            return round(np.random.uniform(2.0, 4.0), 2)
        except Exception:
            return 2.0

    @staticmethod
    async def _progress(cb, stage, pct, msg):
        if cb is None:
            return
        try:
            r = cb(stage, pct, msg)
            if asyncio.iscoroutine(r):
                await r
        except Exception as e:
            logger.debug(f"[VHTS] progress_cb 异常: {e}")


vhts_service = VHTSService()