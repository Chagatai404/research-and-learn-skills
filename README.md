# Research & Learn

Name a goal. Research & Learn works out the few things you need for it, checks what you already know, and gives you one useful next step at a time. It remembers your answers, searches your own course material and papers, and can grade work you write by hand on a tablet.

It runs inside **Claude Code** or **Codex**, uses **Obsidian** as its interface, and keeps your data on your computer. MIT licensed, with no account and no telemetry.

## What you can ask for

| You want to | Say something like |
|---|---|
| Learn toward a goal | "I want to understand quantum phase estimation. Check what I know first." |
| Continue | "Continue QC101." |
| Practise on paper or a tablet | "Make me a worksheet on separability." |
| Find something in your own material | "Where do my notes derive the Cramér–Rao bound?" |
| Follow videos | "Build a video playlist from my syllabus, in prerequisite order." |
| Research a question | "Investigate this claim, and test the strongest alternative explanation." |
| Check or defend a result | "Audit whether this figure supports this claim." |

## Install

You need Python 3.11 or later and either Claude Code or Codex.

**Claude Code**

```shell
claude plugin marketplace add Chagatai404/research-and-learn-skills
claude plugin install research-and-learn@research-and-learn
```

**Codex**

```shell
codex plugin marketplace add Chagatai404/research-and-learn-skills
codex plugin add research-and-learn@research-and-learn
```

Open a new chat afterwards. For an offline install or another agent that supports skills, download a ZIP from [Releases](https://github.com/Chagatai404/research-and-learn-skills/releases): `research-and-learn-plugin.zip` is a local plugin marketplace, and `research-and-learn-skills.zip` holds the skills to extract into the host's skills folder (keep `research-and-learn-support` next to them).

Optional tools add features, and everything else works without them:

| Tool | Adds |
|---|---|
| [Obsidian](https://obsidian.md) | Home page, goal lists, route maps |
| [FineNotes](https://github.com/Joost-8/FineNotes) (Obsidian plugin, GPL, installed separately) | Handwriting on worksheets |
| LuaLaTeX or Typst | Worksheet PDFs |
| Poppler and Pillow | Reading PDFs, and page images for grading |
| Pandoc | Indexing Word and PowerPoint files |

## First steps

1. **Set up your vault** (optional, about five minutes): follow [docs/setup.md](docs/setup.md). It also covers pairing a tablet.
2. **Tell the agent your goal.** It proposes the prerequisites, asks a few short questions, and starts from what you can already do.
3. **Say "continue"** whenever you come back. Your place is saved, and it is the same in Claude Code and Codex.

## How it decides what comes next

- Each goal has a small graph of what it needs. When there are alternative routes, it picks the one with the lowest estimated time and keeps the others available.
- Unknown is not the same as wrong, so it checks before it teaches.
- Only work you do without help counts as evidence. Watching a video, or being right after a hint, does not.
- An old success leads to a quick check, not a repeated lesson.
- Every suggestion comes with its reason, and you can always choose something else.

## Search your own material

Register the folders that hold your course files, papers and notes. They are indexed where they are, and nothing is copied or uploaded.

```shell
python scripts/workspace.py kag sources add PATH_TO_COURSE_FOLDER --scope course --id qc101
python scripts/workspace.py sync
python scripts/workspace.py kag ask "order finding" --scope-id qc101
```

Answers point to the exact file and page.

Add notes, rename folders and delete files as needed. At the start of a session, `sync` updates search, follows verified folder moves and retains missing files in the index for 60 days. It takes about a second and uses no model. It asks for a decision when an attached folder is missing or replaced.

Files such as `.env`, keys and databases are never read. Your agent reads scanned and handwritten pages according to the scope's permission, saves the transcripts locally, and labels them according to who checked them. Details: [references/kag.md](references/kag.md).

## Your data

Your learning record, private grading criteria, search index and backups are in `~/.research-and-learn/`, outside your vault. Read [docs/privacy.md](docs/privacy.md) for what reaches a model and when.

To move to another computer, copy your vault, then transfer the learning record:

```shell
python scripts/profile.py backup PATH_TO_BACKUP     # on the old computer
python scripts/profile.py restore PATH_TO_BACKUP    # on the new one, before your first lesson
```

## Documentation

- [Setup](docs/setup.md): Obsidian, FineNotes, tablet sync, undoing changes
- [Compatibility](docs/compatibility.md): what has been tested, and what has not
- [Privacy](docs/privacy.md)
- [Vault structure](references/vault-structure.md): where each kind of note goes
- [Architecture](docs/architecture.md), for contributors
- [FineNotes format notes](docs/finenotes.md), for contributors
- [Using a local Ollama model](docs/local-ollama.md)
- [Integrating the skills into another application](references/integration/README.md)

## Develop

```shell
python -m pip install "jsonschema>=4,<5"
python -m unittest discover -s tests
python scripts/build_plugin.py
python scripts/verify_distribution.py 1.5.1
```

The build writes both ZIPs, a local marketplace and `SHA256SUMS` to `dist/`. `skills/` holds the agent instructions, `runtime/` the Python code (standard library only), and `references/` the guides the agents read.

Research & Learn is an open-source project by [Ilimni](https://ilimni.io).
