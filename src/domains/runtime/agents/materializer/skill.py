
import json
import asyncio
import logging

import re

log = logging.getLogger(__name__)


def _extract_skill_description(skill_md: str) -> str:
    """从 SKILL.md 的 YAML frontmatter 提取单行 description，缺失时返回空串。"""
    if not skill_md:
        return ""
    text = skill_md.lstrip("\ufeff")
    if not text.startswith("---"):
        return ""
    parts = text.split("---", 2)
    if len(parts) < 3:
        return ""
    m = re.search(r"(?m)^description\s*:\s*(.+?)\s*$", parts[1])
    if not m:
        return ""
    val = m.group(1).strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        val = val[1:-1].strip()
    return " ".join(val.splitlines()).strip()


class MaterializeStage:
    SKILL_UPLOADED = "skill_uploaded"
    SKILL_UPLOAD_FAIL = "skill_upload_fail"
    SKILL_MATERIALIZED = "skill_materialized"
    SKILL_MATERIALIZE_FAIL = "skill_materialize_fail"
    SKILL_FAIL = "skill_fail"
    PROJECT_INFO_MATERIALIZED = "project_info_materialized"
    KNOWLEDGE_MATERIALIZED = "knowledge_materialized"
    KNOWLEDGE_FAIL = "knowledge_fail"


class SkillMaterializeError(Exception):
    pass


class SkillMaterializer:

    def __init__(self, sink, env: dict, progress=None, log_tag: str = ""):
        self._sink = sink
        self._env = env
        self._progress_cb = progress
        self._log_tag = log_tag

    async def _progress(self, stage: str, detail: str = "") -> None:
        if not self._progress_cb:
            return
        try:
            await self._progress_cb(stage, detail)
        except Exception:
            pass

    async def materialize(self, task: dict, prompt: str) -> str:
        _skill_obs_url = self._env.get("SKILL_OBS_URL", "")
        _skill_files = task.get("skill_files", "")

        # ③ 都没有或空 → 不物化，直接替换占位符
        # 注意: skill_files 可能是 "{}"（空 JSON 字符串），not "{}" = False（非空字符串）
        # 需要解析判断是否真的有可内联物化的技能文件（排除仅含 __obs_key__ 的引用标记）
        _inline_sf: dict[str, dict] = {}
        if _skill_files:
            try:
                _sf_check = json.loads(_skill_files) if isinstance(_skill_files, str) else _skill_files
                if isinstance(_sf_check, dict):
                    for _sn, _files in _sf_check.items():
                        if isinstance(_files, dict) and _files and "__obs_key__" not in _files:
                            _inline_sf[str(_sn)] = _files
            except Exception:
                pass
        _has_skill_files = bool(_inline_sf)

        if not _skill_obs_url and not _has_skill_files:
            return self._replace_skill_dir(prompt)

        _materialized = False
        _materialized_names: list[str] = []

        if _skill_obs_url:
            try:
                await asyncio.to_thread(self._sink.upload_skill, _skill_obs_url)
                log.info(f"{self._log_tag}skill uploaded: url={_skill_obs_url[:60]}")
                await self._progress(MaterializeStage.SKILL_UPLOADED, f"url={_skill_obs_url[:60]}")
                _materialized = True
                _primary_sn = str(task.get("skill") or "").strip()
                if _primary_sn:
                    _materialized_names.append(_primary_sn)
            except Exception as e:
                log.warning(f"{self._log_tag}skill OBS upload failed, fallback to skill_files: {e}")
                await self._progress(MaterializeStage.SKILL_UPLOAD_FAIL, f"err={e}")

        # ② 始终物化非 __obs_key__ 的内联 skill_files（既作为 OBS 失败降级，也确保多选 Flow 能力技能随主技能一并落盘）
        _engine_name = str(
            task.get("engine") or task.get("backend") or self._env.get("GRAPE_ENGINE") or ""
        ).strip().lower()
        _repo_dir = str(getattr(self._sink, "repo_dir", "") or "").rstrip("/")
        _native_dirs: list[str] = []
        if _engine_name == "opencode":
            _oc_cfg = "/tmp/.grape-opencode"
            _native_dirs.append(f"{_oc_cfg}/skills")
            self._env.setdefault("OPENCODE_CONFIG_DIR", _oc_cfg)
        elif _engine_name in ("codex", "hwcloud") and _repo_dir:
            _native_dirs.append(f"{_repo_dir}/.agents/skills")
        elif _engine_name == "dsh" and _repo_dir:
            _native_dirs.append(f"{_repo_dir}/.dsh/skills")
            _native_dirs.append(f"{_repo_dir}/.agents/skills")

        if _has_skill_files:
            try:
                _skill_dir = self._sink.skill_dir
                if not _skill_dir:
                    _skill_dir = f"{_repo_dir}/.skills" if _repo_dir else "/home/user/repo/.skills"
                _count = 0
                for _sn, files in _inline_sf.items():
                    _sn_written = 0
                    for rel, content in files.items():
                        try:
                            await asyncio.to_thread(
                                self._sink.write_file, _skill_dir, f"{_sn}/{rel}", content
                            )
                            _count += 1
                            _sn_written += 1
                            for _ndir in _native_dirs:
                                try:
                                    await asyncio.to_thread(
                                        self._sink.write_file, _ndir, f"{_sn}/{rel}", content
                                    )
                                except Exception as _ne:
                                    log.debug(
                                        f"{self._log_tag}native skill mirror skipped "
                                        f"dir={_ndir} rel={rel}: {_ne}"
                                    )
                        except Exception as e:
                            log.warning(f"{self._log_tag}skill write_file failed: rel={rel}, err={e}")
                    if _sn_written > 0 and _sn not in _materialized_names:
                        _materialized_names.append(_sn)
                if _count > 0:
                    log.info(f"{self._log_tag}skill_files materialized: files={_count}")
                    await self._progress(MaterializeStage.SKILL_MATERIALIZED, f"files={_count}")
                    _materialized = True
                elif not _materialized:
                    log.warning(f"{self._log_tag}skill_files materialize produced 0 files")
                    await self._progress(MaterializeStage.SKILL_MATERIALIZE_FAIL, "0 files")
            except Exception as e:
                log.warning(f"{self._log_tag}skill_files materialize failed: {e}")
                if not _materialized:
                    await self._progress(MaterializeStage.SKILL_MATERIALIZE_FAIL, f"err={e}")

        # 降级全部失败 → 中断
        if not _materialized:
            await self._progress(MaterializeStage.SKILL_FAIL, "OBS + skill_files both failed")
            raise SkillMaterializeError(
                "skill materialize failed: OBS upload failed + skill_files fallback failed"
            )

        prompt = self._replace_skill_dir(prompt)
        if _materialized_names and "<available_skills>" not in prompt:
            _lines = []
            for _sn in _materialized_names:
                _files = _inline_sf.get(_sn) or {}
                _desc = ""
                for _rel, _content in _files.items():
                    if _rel.replace("\\", "/").lstrip("./") == "SKILL.md" and isinstance(_content, str):
                        _desc = _extract_skill_description(_content)
                        break
                if _desc:
                    _lines.append(f"- `{_sn}` → `.skills/{_sn}/SKILL.md` — {_desc}")
                else:
                    _lines.append(f"- `{_sn}` → `.skills/{_sn}/SKILL.md`")
            prompt = (
                f"{prompt}\n\n<available_skills>\n"
                + "\n".join(_lines)
                + "\n</available_skills>"
            )
        return prompt

    def _replace_skill_dir(self, prompt: str) -> str:
        _repo_dir = str(getattr(self._sink, "repo_dir", "") or "").rstrip("/")
        _skill_dir = self._sink.skill_dir or (f"{_repo_dir}/.skills" if _repo_dir else "/home/user/repo/.skills")
        return prompt.replace("{{SKILL_DIR}}", _skill_dir)
