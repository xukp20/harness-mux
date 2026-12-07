# Harness Mux GitHub Release Template & Standard

Every GitHub Release MUST follow this exact title and body structure so the GitHub Releases page remains clean, scannable, and consistently bilingual across English and Simplified Chinese.

## 1. Release Title

Format:

```text
vX.Y.Z — <Short English Theme (3–8 words)>
```

Examples:
- `v0.6.1 — Windows ACL Auto-Repair, macOS Lock Fix & 3-OS CI`
- `v0.7.0 — Default Provider Routing Modes & Bilingual Docs`

Rules:
- Always start with `vX.Y.Z — ` (em-dash with spaces).
- Never use generic titles like `Harness Mux vX.Y.Z`.

## 2. Release Body

Rules:
- **Do NOT repeat the version heading** (`## Harness Mux vX.Y.Z`) inside the body; GitHub already displays the title and tag.
- **Strict Top-Bottom Bilingual Split**: Put the complete **English** section on top, followed by `---`, followed by the complete **简体中文** section below. **Never mix English and Chinese in the same heading, bullet title, or sentence.**
- **Omit empty sections**: Only include sections that apply (`Highlights`, `Fixes`, `Improvements`, `Verification` / `新功能`, `修复`, `优化`, `验证`).

### Template

```markdown
### Highlights
- **Feature Name**: Concise 1–2 sentence explanation of what changed and why it matters.

### Fixes
- **Fix Name**: Concise explanation of the issue and fix.

### Improvements
- **Improvement Name**: Concise explanation of ergonomics, reliability, or docs updates.

### Verification
- Local isolated full suite (`HMUX_TEST_BINARY=/path/to/codex pytest -q`): **N passed, 0 failed**
- GitHub Actions 3-OS matrix (`ubuntu-latest`, `macos-latest`, `windows-latest`): **all passed**

---

### 新功能
- **功能名称**：1–2 句清晰说明新增能力与使用方式。

### 修复
- **修复项名称**：简要说明根因与修复后的行为。

### 优化
- **优化项名称**：简要说明体验、稳定性或文档优化。

### 验证
- 本地隔离全量回归（含原生 Codex 验收）：**N 项通过，0 失败**
- GitHub Actions 三平台真机矩阵（Linux / macOS / Windows）：**全部通过**
```

## 3. Pre-Release Checklist

1. Bump `version` in `pyproject.toml` and `__version__` in `src/harness_mux/__init__.py`.
2. Update both `CHANGELOG.md` and `CHANGELOG.zh-CN.md` (and keep `docs/` and `docs/zh-CN/` in sync).
3. Run isolated full tests locally with a real native binary (`HMUX_TEST_BINARY=/path/to/codex pytest -q tests/`).
4. Push `main` and confirm `.github/workflows/ci.yml` passes across `ubuntu-latest`, `macos-latest`, and `windows-latest`.
5. Create annotated tag `vX.Y.Z`, push `vX.Y.Z`, and publish the GitHub Release using the bilingual template above.
6. Confirm `.github/workflows/release-asset.yml` passes its 3-OS release verification matrix and attaches all 5 assets (`.whl`, `.tar.gz` sdist, `bundle.tar.gz`, `bundle.zip`, `SHA256SUMS.txt`).
