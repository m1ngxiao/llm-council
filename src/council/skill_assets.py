"""Antigravity Skill template and zero-dependency attachment extractor for `/council`."""

from __future__ import annotations

EXTRACT_ATTACHMENTS_SCRIPT = '''#!/usr/bin/env python3
"""Zero-dependency attachment pre-extractor for llm-council Antigravity Skill.

Extracts structured Markdown, tables, speaker notes, embedded diagrams, and archive contents
from `.pptx`, `.docx`, `.xlsx`, `.zip`, `.tar.gz`, and text files into `<workspace>/.council/inputs/`
so read-only Stage 1/2 council models (`agy --mode=plan` / `codex --sandbox read-only`) and
Stage 3/4 sandbox agents can read every detail cleanly.
"""

from __future__ import annotations

import argparse
import re
import shutil
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

MAX_ARCHIVE_FILES = 2500
MAX_ARCHIVE_BYTES = 150 * 1024 * 1024  # 150 MB ceiling against zip bombs
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"}
TEXT_EXTS = {
    ".md", ".txt", ".rst", ".csv", ".tsv", ".json", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".xml", ".html", ".css", ".js", ".ts", ".tsx", ".jsx",
    ".py", ".go", ".rs", ".c", ".cc", ".cpp", ".h", ".hpp", ".java", ".kt",
    ".sql", ".sh", ".ps1", ".bat",
}


def _safe_stem(path: Path) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._\\u4e00-\\u9fff-]+", "_", path.stem).strip("_")
    return cleaned or "attachment"


def _slide_sort_key(member_name: str) -> int:
    m = re.search(r"(\\d+)\\.xml$", member_name)
    return int(m.group(1)) if m else 999999


def _md_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    col_count = max(len(r) for r in rows)
    if col_count == 0:
        return ""
    norm = [r + [""] * (col_count - len(r)) for r in rows]
    clean = [[cell.replace("|", "\\\\|").replace("\\n", " ").strip() for cell in r] for r in norm]
    lines = [
        "| " + " | ".join(clean[0]) + " |",
        "| " + " | ".join(["---"] * col_count) + " |",
    ]
    for r in clean[1:]:
        lines.append("| " + " | ".join(r) + " |")
    return "\\n".join(lines)


def _extract_pptx(src: Path, out_dir: Path) -> tuple[Path, list[Path]]:
    ns = {
        "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
        "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    }
    stem = _safe_stem(src)
    md_out = out_dir / f"{stem}_pptx.md"
    media_dir = out_dir / f"{stem}_media"
    extracted_images: list[Path] = []

    lines: list[str] = [f"# PPTX 附件提取：{src.name}", ""]
    with zipfile.ZipFile(src, "r") as zf:
        names = zf.namelist()
        slides = sorted(
            [n for n in names if n.startswith("ppt/slides/slide") and n.endswith(".xml")],
            key=_slide_sort_key,
        )
        notes_map = {
            _slide_sort_key(n): n
            for n in names
            if n.startswith("ppt/notesSlides/notesSlide") and n.endswith(".xml")
        }

        for member in names:
            if member.startswith("ppt/media/") and Path(member).suffix.lower() in IMAGE_EXTS:
                media_dir.mkdir(parents=True, exist_ok=True)
                img_dst = media_dir / Path(member).name
                img_dst.write_bytes(zf.read(member))
                extracted_images.append(img_dst)

        for idx, slide_member in enumerate(slides, start=1):
            slide_num = _slide_sort_key(slide_member)
            root = ET.fromstring(zf.read(slide_member))
            lines.append(f"## Slide {idx}")
            lines.append("")

            # Extract text paragraphs from shapes
            for sp in root.findall(".//p:sp", ns):
                paras: list[str] = []
                for p_elem in sp.findall(".//a:p", ns):
                    runs = [t.text for t in p_elem.findall(".//a:t", ns) if t.text]
                    joined = "".join(runs).strip()
                    if joined:
                        paras.append(joined)
                if paras:
                    for p_text in paras:
                        lines.append(f"- {p_text}")
                    lines.append("")

            # Extract tables
            for tbl in root.findall(".//a:tbl", ns):
                rows: list[list[str]] = []
                for tr in tbl.findall("./a:tr", ns):
                    row_cells: list[str] = []
                    for tc in tr.findall("./a:tc", ns):
                        texts = [t.text for t in tc.findall(".//a:t", ns) if t.text]
                        row_cells.append(" ".join("".join(texts).split()))
                    if any(row_cells):
                        rows.append(row_cells)
                if rows:
                    lines.append(_md_table(rows))
                    lines.append("")

            # Extract speaker notes if present
            note_member = notes_map.get(slide_num)
            if note_member:
                n_root = ET.fromstring(zf.read(note_member))
                note_lines: list[str] = []
                for p_elem in n_root.findall(".//a:p", ns):
                    runs = [t.text for t in p_elem.findall(".//a:t", ns) if t.text]
                    joined = "".join(runs).strip()
                    if joined and not joined.isdigit():
                        note_lines.append(joined)
                if note_lines:
                    lines.append("> **演讲者备注**：" + " / ".join(note_lines))
                    lines.append("")

    if extracted_images:
        lines.append("## 提取的内嵌图表与配图")
        lines.append("")
        for img in extracted_images:
            lines.append(f"- `{img.relative_to(out_dir).as_posix()}`")
        lines.append("")

    md_out.write_text("\\n".join(lines).strip() + "\\n", encoding="utf-8")
    return md_out, extracted_images


def _extract_docx(src: Path, out_dir: Path) -> tuple[Path, list[Path]]:
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    stem = _safe_stem(src)
    md_out = out_dir / f"{stem}_docx.md"
    media_dir = out_dir / f"{stem}_media"
    extracted_images: list[Path] = []
    lines: list[str] = [f"# DOCX 附件提取：{src.name}", ""]

    with zipfile.ZipFile(src, "r") as zf:
        for member in zf.namelist():
            if member.startswith("word/media/") and Path(member).suffix.lower() in IMAGE_EXTS:
                media_dir.mkdir(parents=True, exist_ok=True)
                img_dst = media_dir / Path(member).name
                img_dst.write_bytes(zf.read(member))
                extracted_images.append(img_dst)

        if "word/document.xml" in zf.namelist():
            root = ET.fromstring(zf.read("word/document.xml"))
            body = root.find("./w:body", ns)
            if body is not None:
                for child in list(body):
                    tag = child.tag.rsplit("}", 1)[-1]
                    if tag == "p":
                        texts = [t.text for t in child.findall(".//w:t", ns) if t.text]
                        para = "".join(texts).strip()
                        if para:
                            lines.append(para)
                            lines.append("")
                    elif tag == "tbl":
                        rows: list[list[str]] = []
                        for tr in child.findall("./w:tr", ns):
                            cells: list[str] = []
                            for tc in tr.findall("./w:tc", ns):
                                texts = [t.text for t in tc.findall(".//w:t", ns) if t.text]
                                cells.append(" ".join("".join(texts).split()))
                            if any(cells):
                                rows.append(cells)
                        if rows:
                            lines.append(_md_table(rows))
                            lines.append("")

    md_out.write_text("\\n".join(lines).strip() + "\\n", encoding="utf-8")
    return md_out, extracted_images


def _extract_xlsx(src: Path, out_dir: Path) -> Path:
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    stem = _safe_stem(src)
    md_out = out_dir / f"{stem}_xlsx.md"
    lines: list[str] = [f"# XLSX 附件提取：{src.name}", ""]

    with zipfile.ZipFile(src, "r") as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            s_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in s_root.findall("./s:si", ns):
                texts = [t.text for t in si.findall(".//s:t", ns) if t.text]
                shared.append("".join(texts))

        sheets = sorted(
            [n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")],
            key=_slide_sort_key,
        )
        for idx, sheet_member in enumerate(sheets, start=1):
            sh_root = ET.fromstring(zf.read(sheet_member))
            rows: list[list[str]] = []
            for row_el in sh_root.findall(".//s:sheetData/s:row", ns):
                vals: list[str] = []
                for c_el in row_el.findall("./s:c", ns):
                    c_type = c_el.attrib.get("t", "")
                    v_el = c_el.find("./s:v", ns)
                    raw_v = v_el.text if (v_el is not None and v_el.text is not None) else ""
                    if c_type == "s" and raw_v.isdigit():
                        s_idx = int(raw_v)
                        vals.append(shared[s_idx] if s_idx < len(shared) else raw_v)
                    else:
                        inline_t = [t.text for t in c_el.findall(".//s:t", ns) if t.text]
                        vals.append("".join(inline_t) if inline_t else raw_v)
                if any(v.strip() for v in vals):
                    rows.append(vals)
            if rows:
                lines.append(f"## Sheet {idx}")
                lines.append("")
                lines.append(_md_table(rows[:200]))
                lines.append("")

    md_out.write_text("\\n".join(lines).strip() + "\\n", encoding="utf-8")
    return md_out


def _safe_extract_zip(src: Path, out_dir: Path) -> Path:
    dest = (out_dir / f"{_safe_stem(src)}_unzipped").resolve()
    dest.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    count = 0

    with zipfile.ZipFile(src, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            count += 1
            if count > MAX_ARCHIVE_FILES:
                raise ValueError(f"Archive {src.name} exceeds max file count ({MAX_ARCHIVE_FILES})")
            total_bytes += info.file_size
            if total_bytes > MAX_ARCHIVE_BYTES:
                raise ValueError(f"Archive {src.name} exceeds max unpacked size ({MAX_ARCHIVE_BYTES} bytes)")
            target = (dest / info.filename).resolve()
            if not target.is_relative_to(dest):
                raise ValueError(f"Blocked Zip-Slip path traversal in {src.name}: {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as rfh, target.open("wb") as wfh:
                shutil.copyfileobj(rfh, wfh)
    return dest


def _safe_extract_tar(src: Path, out_dir: Path) -> Path:
    dest = (out_dir / f"{_safe_stem(src)}_untarred").resolve()
    dest.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    count = 0

    with tarfile.open(src, "r:*") as tf:
        for member in tf.getmembers():
            if member.isdir():
                continue
            if member.issym() or member.islnk():
                continue
            count += 1
            if count > MAX_ARCHIVE_FILES:
                raise ValueError(f"Archive {src.name} exceeds max file count ({MAX_ARCHIVE_FILES})")
            total_bytes += max(0, member.size)
            if total_bytes > MAX_ARCHIVE_BYTES:
                raise ValueError(f"Archive {src.name} exceeds max unpacked size ({MAX_ARCHIVE_BYTES} bytes)")
            target = (dest / member.name).resolve()
            if not target.is_relative_to(dest):
                raise ValueError(f"Blocked path traversal in {src.name}: {member.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted_f = tf.extractfile(member)
            if extracted_f is not None:
                with extracted_f, target.open("wb") as wfh:
                    shutil.copyfileobj(extracted_f, wfh)
    return dest


def main() -> int:
    parser = argparse.ArgumentParser(description="Pre-extract attachments into .council/inputs/ for llm-council.")
    parser.add_argument("--out-dir", required=True, help="Target .council/inputs directory")
    parser.add_argument("files", nargs="+", help="Attachment file paths")
    args = parser.parse_args()

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    index_lines: list[str] = [
        "# 外部附件预处理索引（供 Council 全部席位只读审阅）",
        "",
    ]
    visual_files: list[Path] = []

    for raw_f in args.files:
        src = Path(raw_f).resolve()
        if not src.exists():
            index_lines.append(f"- **[未找到文件]** `{raw_f}`")
            continue

        lower_name = src.name.lower()
        suffix = src.suffix.lower()

        if suffix == ".pptx":
            md_path, imgs = _extract_pptx(src, out_dir)
            index_lines.append(f"- **PPTX 演示稿** `{src.name}` → 已提取结构化正文与表格至 `{md_path.name}`")
            visual_files.extend(imgs)
        elif suffix == ".docx":
            md_path, imgs = _extract_docx(src, out_dir)
            index_lines.append(f"- **DOCX 文档** `{src.name}` → 已提取正文与表格至 `{md_path.name}`")
            visual_files.extend(imgs)
        elif suffix == ".xlsx":
            md_path = _extract_xlsx(src, out_dir)
            index_lines.append(f"- **XLSX 表格** `{src.name}` → 已提取工作表至 `{md_path.name}`")
        elif suffix == ".zip":
            unzip_dir = _safe_extract_zip(src, out_dir)
            sub_count = sum(1 for p in unzip_dir.rglob("*") if p.is_file())
            index_lines.append(
                f"- **ZIP 压缩包** `{src.name}` → 已安全解包至 `{unzip_dir.name}/`（共 {sub_count} 个文件）"
            )
        elif lower_name.endswith((".tar.gz", ".tgz", ".tar", ".tar.bz2", ".tar.xz")):
            untar_dir = _safe_extract_tar(src, out_dir)
            sub_count = sum(1 for p in untar_dir.rglob("*") if p.is_file())
            index_lines.append(
                f"- **TAR 归档包** `{src.name}` → 已安全解包至 `{untar_dir.name}/`（共 {sub_count} 个文件）"
            )
        elif suffix in IMAGE_EXTS or suffix == ".pdf":
            staged = out_dir / src.name
            if staged != src:
                shutil.copy2(src, staged)
            visual_files.append(staged)
            index_lines.append(
                f"- **多模态图文/PDF** `{src.name}` → 已暂存至 `{staged.name}`（请结合 `VISUAL_NOTES.md` 阅读）"
            )
        elif suffix in TEXT_EXTS or src.stat().st_size < 2 * 1024 * 1024:
            staged = out_dir / src.name
            if staged != src:
                shutil.copy2(src, staged)
            index_lines.append(f"- **参考文件** `{src.name}` → `{staged.name}`")
        else:
            index_lines.append(f"- **二进制大文件（未拷贝）** `{src.name}` (原路径: `{src}`)")

    if visual_files:
        index_lines.extend(["", "## 待外层 Agent 视觉补充的图表/PDF 清单", ""])
        for vf in visual_files:
            rel = vf.relative_to(out_dir).as_posix() if vf.is_relative_to(out_dir) else str(vf)
            index_lines.append(f"- `{rel}`")

    idx_path = out_dir / "ATTACHMENTS_INDEX.md"
    idx_path.write_text("\\n".join(index_lines).strip() + "\\n", encoding="utf-8")
    print(f"[OK] Attachments indexed at: {idx_path}")
    for vf in visual_files:
        print(f"[VISUAL_INSPECT_NEEDED] {vf}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


SKILL_MD_TEMPLATE = """---
name: council
description: >-
  Invoke llm-council for multi-model blind architecture deliberation (Gemini 4 Carbon High +
  GPT-6.3 Astra Max + Claude Opus 5.5 High) and the 4-stage Forge engineering pipeline
  (Stage 1 Blind Council -> Stage 2 Gemini 4 Neon XHigh Blueprint -> Stage 3 DeepSeek Flash/Pro Max
  Isolated Worktree Coding -> Stage 4 GPT-6.3 Astra Max Adversarial QA). Activate whenever the user
  mentions `/council`, `council`, "多模型会审/盲审", "三巨头评审", or asks to run the Forge multi-model
  development workflow (including with `.pptx`, `.zip`, `.docx`, `.xlsx`, `.pdf`, or image attachments).
---

# `/council` — 多模型去名盲审与四阶段三道门禁研发流水线

本技能将当前 Antigravity 对话窗口作为**前台多模态调度官**，通过本机全局安装的 `council` CLI 调度四阶段异构专家团，默认严格执行 **「三道人工审批门禁（Three-Gate Progressive Approval）」**。

---

## Step 0：附件与多模态图表预处理（当用户附带或指定了外部文件时必做）

`council` 的 Stage 1 与 Stage 2 运行在严格只读沙箱中（`agy --mode=plan` / `codex --sandbox read-only`），无法自行解压 `.zip` 或解析 `.pptx` 二进制包。若用户在对话中拖入或指定了 `.pptx`、`.docx`、`.xlsx`、`.zip`、`.tar.gz`、`.pdf` 或架构截图：

1. **运行内置零依赖解包提取器**，将资料统一解包转换为 Markdown 落入 `<workspace>/.council/inputs/`（已在 `.gitignore` 中，零污染工作区）：
   ```powershell
   python "<本 SKILL.md 所在目录>/scripts/extract_attachments.py" --out-dir "<workspace>/.council/inputs" "<附件路径1>" "<附件路径2>"
   ```
2. **多模态读图补全（关键）**：若脚本输出 `[VISUAL_INSPECT_NEEDED]`（如用户传入的图片/PDF，或从 PPT 中提取出的系统架构框图 `*_media/*.png`），**请立即使用你的 `read_file` 工具查看这些图片/PDF**，将图中的模块拓扑、连线箭头方向、关键指标整理写入 `<workspace>/.council/inputs/VISUAL_NOTES.md`。
3. **注入命题路径**：在传给 `council` 的命题末尾显式附上：
   `（请务必先只读查阅工作区 .council/inputs/ 目录下的 ATTACHMENTS_INDEX.md、提取文档与 VISUAL_NOTES.md）`。

---

## 默认标准流程：三道门禁逐级审批（Three-Gate SOP）

除非用户明确要求“只做纯方案评审”或“一镜到底全自动跑完”，否则**默认按以下三步逐级暂停汇报、等待用户在聊天窗口拍板后再推进下一步**。

> **长耗时命令执行准则**：`council` 每个阶段可能耗时 1～6 分钟。调用 `run_command` 时请设置合理的后台等待与 `NotificationTimeoutSeconds`（如 `300`），等待后台任务完成系统自动唤醒，**切勿轮询或提前强杀进程**。退出码 `2` 代表“到达审批门禁正常暂停（`PAUSED_*`）”，并非报错！

### 门禁一（Gate 1）：Stage 1 三巨头盲审 → 停下请用户【审方案】

1. 启动流水线并同时挂载 Stage 1 与 Stage 2 门禁开关：
   ```powershell
   council forge "<提炼后的清晰需求命题>" --pause-after-stage1 --pause-after-blueprint --workspace "<workspace>"
   ```
2. 待命令暂停返回（`exit code = 2`，状态 `PAUSED_STAGE1_APPROVAL` 或 `PAUSED_PARETO_APPROVAL`）后，读取 `<workspace>/.council/<session_id>/FINAL_CONSENSUS.md`。
3. **向用户精炼汇报并停下等待拍板**：
   - 定稿主推架构方案的核心设计；
   - 若为帕累托双轨分叉（`PARETO_FORK`），清晰对比 **Branch A** 与 **Branch B** 的取舍及反转阈值；
   - 三巨头指出的关键残余边界风险（`Residual Risks`）；
   - 询问用户：**“Stage 1 架构方案是否认可？认可我即进入 Stage 2 生成文件级施工蓝图（如需调整方向请直接指出）。”**

### 门禁二（Gate 2）：Stage 2 Neon XHigh 编译施工图 → 停下请用户【审文件级施工图】

1. 用户批准 Gate 1 后，从断点续跑进入 Stage 2（会自动跳过已完成的 Stage 1，并在编译完蓝图后暂停）：
   ```powershell
   council forge-resume <session_id> --pause-after-blueprint --workspace "<workspace>"
   ```
2. 待命令暂停返回（`exit code = 2`，状态 `PAUSED_BLUEPRINT_APPROVAL`）后，读取 `<workspace>/.council/<session_id>/IMPLEMENTATION_BLUEPRINT.json`（或 `FORGE_REPORT.md` 的 Stage 2 章节）。
3. **向用户清晰列出并停下等待拍板**：
   - 拟新建 / 修改 / 删除的目标文件清单（`target_files`）与核心类/函数接口签名；
   - 严禁破坏的不变量（`invariants`）与验收测试矩阵（`verification_matrix`）；
   - 询问用户：**“Stage 2 文件级施工蓝图是否通过？通过后我将启动 Stage 3 (DeepSeek) ↔ Stage 4 (Astra Max) 隔离沙箱编码与对抗测试。”**
   - *若用户提出修改意见*：
     - 想修改后再审一次新版蓝图：
       `council forge-resume <session_id> --blueprint-feedback "<用户修改意见>" --pause-after-blueprint --workspace "<workspace>"`
     - 想按修改意见重编蓝图后直接进入编码测试不再暂停：
       `council forge-resume <session_id> --blueprint-feedback "<用户修改意见>" --workspace "<workspace>"`

### 门禁三（Gate 3）：Stage 3 ↔ Stage 4 编码与对抗测试全绿 → 停下请用户【审合入】

1. 用户批准 Gate 2 后，续跑执行隔离 Git Worktree 编码与红队对抗测试自动热修闭环（**不加** `--pause-after-blueprint`）：
   ```powershell
   council forge-resume <session_id> --workspace "<workspace>"
   ```
2. 待命令完成返回（`exit code = 0`，状态 `FORGE_COMPLETED`）后，读取 `<workspace>/.council/<session_id>/FORGE_REPORT.md` 与 `implementation.diff`。
3. **向用户汇报交付摘要并请示合入**（此时主工作区仍 100% 未被改动）：
   - 实际变更文件列表、选定的 DeepSeek 路由、经历了几轮 QA 热修；
   - `GPT-6.3 Astra Max` 真实执行的测试命令输出与残余风险核销结果；
   - 询问用户：**“对抗测试已全绿灯通过，是否执行 `council apply` 合入主工作区？”**
4. **收到用户确认后，一键合入主工作区**：
   ```powershell
   council apply <session_id> --workspace "<workspace>"
   ```

---

## 按用户意图自动切换的快捷变体

当用户在对话中明确表达以下偏好时，灵活切换对应命令：

1. **“只帮我评一下方案 / 只跑 Stage 1，不用写代码”**：
   ```powershell
   council "<架构方案命题>" --preset trinity-max --workspace "<workspace>"
   ```
   （跑完汇报 `FINAL_CONSENSUS.md` 即结束；若用户事后改主意说“按这个方案继续往下写代码”，无需重跑 Stage 1，直接对该 `<session_id>` 执行 `council forge-resume <session_id> --pause-after-blueprint --workspace "<workspace>"` 即可无缝接上 Gate 2！）
2. **“一镜到底 / 全自动跑完不用中途停下来问我”**：
   ```powershell
   council forge "<需求命题>" --workspace "<workspace>"
   ```
   （一口气跑完 `Stage 1 → 2 → 3 ↔ 4`，仅保留最后合入主工作区前的 `council apply` 确认。）
3. **“打开网页战情室看实时直播”** 或 **“超复杂模块换用 `deepseek-pro` 编码”**：
   在 `council forge` 命令上附加 `--ui` 或 `--coder-model deepseek-pro`。
"""
