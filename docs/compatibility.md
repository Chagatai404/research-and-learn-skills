# What has been tested

Last updated 2026-12-08.

| Area | Status | Detail |
|---|---|---|
| Windows 11, Python 3.11 and 3.14 | Tested | Full automated test suite on a real computer |
| Linux and macOS, Python 3.11 and 3.12 | Automated tests only | GitHub runs the suite on Ubuntu (worksheets with LuaLaTeX) and macOS (worksheets with Typst). Obsidian and the agent hosts were not tried there |
| Claude Code and Codex packages | Tested | Both ZIPs are extracted and run in the test suite |
| Profiles from version 1.3 | Tested | The same file keeps working in both versions |
| Worksheet PDFs | Tested | LuaLaTeX and Typst, with quantum computing and statistics content |
| Android tablet with FineNotes 3.0.0 and Syncthing | Tested once | Samsung tablet, one page: worksheet to tablet, writing and erasing, back to the PC, page image for grading |
| Obsidian 1.15.1 on Windows | Partly tested | Generated pages, list queries and a route map opened. Sorting of longer lists was not checked |
| Saved desktop layouts | Not automated | Arrange the panes once, then save them with Obsidian's Workspaces feature |
| Filing a handwritten notebook | Automated tests only | Not yet tried with a notebook that is open on a real tablet. It moves only after you confirm that the tablet has synced, and it can be undone |
| Sync delay on a tablet | Not measured | |
| iPad | Not tested | |
| Starting in Codex and continuing in Claude Code | Not tested end to end | Both use the same files and commands |
| Whether it improves learning | Not evaluated | The tests check the software, not educational results |

**Planner speed.** Choosing the next step took 63 to 129 ms (95th percentile) for goals with close to 1,000 prerequisites on a synthetic graph, and 127 to 158 ms on a deliberately difficult one. The first call after starting takes under a second. Measured on a Ryzen 7 7735HS with Python 3.14, using `benchmarks/frontier/bench.py --quick`.
