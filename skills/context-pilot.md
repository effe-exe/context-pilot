# ContextPilot Skill

## Trigger
Load this skill when:
- The user asks to review, audit, or analyze a project's codebase
- Before spawning any agent (code-review, explore, task) that will work on a project
- The user mentions "context briefing", "project context", or "agent orientation"

## Purpose
Eliminate the token-wasting discovery phase of spawned agents by injecting a pre-generated
project context briefing into their task prompt. Without this, agents waste 30-80% of tokens
on directory listing, file reading, and architecture guessing.

## Activation Procedure

### Step 1: Check for existing briefing
Look for `context-brief.md` in the project root. If it exists, read it and proceed to Step 3.

### Step 2: Generate briefing (if missing or stale)
Run the ContextPilot scanner against the project root:

```bash
python /path/to/context-pilot/scripts/scan.py /project/root --out context-brief.md
```

If the scanner is not installed, generate an inline briefing manually:
1. List the project root directory structure (one `view` call)
2. Read module-level docstrings of each source file (batch `view` calls, first 5 lines)
3. Count lines per file (`wc -l`)
4. Trace imports between modules (one `grep` for internal imports)
5. Compose a compact briefing following the format below

### Step 3: Inject into spawned agents
When spawning any agent that will work on this project, **prepend the briefing to the task prompt**:

```
Read the following project context first, then proceed with your task:

[contents of context-brief.md]

---
Your task: [original task description]
```

For agents that need detailed implementation review, add after the briefing:
```
Now read these specific files for your task: [targeted file list]
```

## Briefing Format (for manual generation)

When generating a briefing manually, produce this structure:

```markdown
# Project Context Briefing

## Overview
- **Language**: [language]
- **Source files**: N (X lines)
- **Test files**: M (Y lines, Z% coverage ratio)
- **Entry points**: [list]

## Module Map
| Path | Lines | Responsibility |
|------|-------|---------------|
| module.py | 123 | One-sentence description from docstring |

## Dependency Graph
[Mermaid diagram or text: which modules import which]

## Data Flows
### Entry Point A
- main() → step1() → step2() → output

## Configuration & Environment
- `ENV_VAR` — description

## Test Coverage
| Test File | Lines | Covers |
|-----------|-------|--------|

## Key Observations
- Framework/library indicators
- GPU/ML requirements
- Platform dependencies
```

## Maintenance
Re-generate the briefing when:
- The user adds significant new modules or changes architecture
- Explicitly requested ("update context", "re-scan project")
- The briefing is older than the last major commit (check with `git log`)

## Token Savings
| Scenario | Without ContextPilot | With ContextPilot | Saved |
|----------|---------------------|-------------------|-------|
| Code review (15 modules) | ~80k tokens discovery | ~3k briefing + targeted reads | **60-75k** |
| Bug investigation | ~40k discovery | ~3k + 2-3 targeted reads | **30-35k** |
| Architecture question | ~20k discovery | ~3k briefing read | **15-17k** |
