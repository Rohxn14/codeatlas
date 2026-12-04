# The agent, its tools and the MCP server

Modules: `src/codeatlas/agent/tools.py`, `loop.py`, `prompts.py`, `leads.py`, `mcp_server.py`,
`__main__.py`.

## What

A question-answering agent over one indexed snapshot, and an MCP server that gives Claude
Code (or any MCP client) the same tools.

- **Tools** (`tools.py`): twelve plain functions over a `GraphStore` and a snapshot id.
  Each has a `ToolSpec` (name, description, JSON schema). Every result is a JSON dict of
  at most about 4,000 characters, says when it was cut short (`truncated`, `omitted`),
  and carries a `citation` (`repo@sha:path:line`) for each symbol it names.
- **Loop** (`loop.py`): `ask(question, store, snapshot_id, client)` lets a model call the
  tools until it answers, then checks every citation in the answer and writes a trajectory.
- **MCP server** (`mcp_server.py`): lists the same tool specs and runs the same functions
  over stdio.

Ask from the command line (the `codeatlas ask` command is wired up later by T18):

```
python -m codeatlas.agent ask "what calls UserService.create_user?" --db .codeatlas/codeatlas.db
```

`--db` defaults to `<data_dir>/codeatlas.db`, the file `codeatlas index` writes (until
Nov 17, 2026 it wrongly defaulted to `codeatlas.sqlite`); `--snapshot` defaults to the most
recently indexed snapshot.

## Why

- **One `ToolSet`, two front ends.** The agent and the MCP server both read
  `ToolSet.specs` and call `ToolSet.call`, so they cannot drift apart. Rejected: writing the
  MCP tools separately with the SDK's decorators, which would derive schemas from Python
  signatures and give Claude Code a different interface from the agent's.
- **Errors are results.** A wrong key returns `{"error": ..., "candidates": [...]}` rather
  than raising, so the model can retry with `search_symbols`. Bad arguments and unknown tool
  names do the same. The MCP server also sets `is_error`.
- **Bounded output.** A tool result that fills the context window makes later steps worse
  and costs credit. `_fit` drops items from the end of the main list until the JSON fits and
  sets `truncated` and `omitted`; a silently short list would let the model say "these are
  all the callers".
- **Keys are forgiving.** `UserService.create_user` works when exactly one symbol has that
  qualname; if several do, the error lists the candidates instead of guessing.
- **Citations are checked, not trusted.** Models invent line numbers. The check is cheap
  (a file lookup and a span comparison) and its result is shown, never used to edit the
  answer. Rejected: asking a second model to verify, which costs credit and can be wrong too.
- **No `run_tests` tool.** The project plan lists a twelfth tool, but CLAUDE.md forbids the
  agent from running code of an indexed repository. `select_tests` only *lists* tests; it
  never executes them.
- **`impact` and `select_tests` are v0.** They answer from CALLS, IMPORTS, CO_CHANGES and
  TESTS edges alone. T12 replaces the body and keeps the signature `impact(keys)`.

## How

### The tools

| Tool | What it does |
| --- | --- |
| `search_symbols(name, kind?, limit?)` | Scans the snapshot's nodes (modules, packages and externals excluded unless `kind` asks for them); exact name or qualname first, then prefix, then substring. A dotted name (`contracts.validate`) also matches the end of the module path plus qualname (`src.pipeline.contracts.validate`), whole parts only; on Nov 19 the model wrote it that way twice and found nothing. A file is found by its path or name (`.gitignore`, also as `gitignore`), and the words models use for kinds are understood (`file`, `method`). |
| `semantic_search(query, k?)` | Uses `codeatlas.search.HybridSearch` with an `EmbeddingClient` when the module has it. If the import fails, or the engine raises (for example no embedding model), it falls back to `store.search_text` (BM25) and says so in `note`/`engine`. |
| `search_docs(query, k?)` | The same search over documentation sections only (D-41, D-42): headings of Markdown and reStructuredText files. Each hit carries the section's `text`, cut at 800 characters, so the model can answer from it without a second call. Added at checkpoint 6. |
| `get_symbol_source(key)` | Signature, docstring, span and numbered source lines (at most 60, and fewer if the JSON would pass the budget). The checkout is the snapshot's `source` when it is a local folder, otherwise `<data_dir>/repos/<owner>__<repo>`; the path is checked to stay inside it. A missing checkout gives `source: null` and a note. |
| `get_file_symbols(path)` | Everything in a file except the module node, in source order, with the file's line count. |
| `find_callers` / `find_callees(key, depth?, min_confidence?)` | `store.graph` filtered to CALLS, then `graph.callers` / `callees`: best product of confidences over paths of up to `depth` (max 3) hops, ranked by confidence. |
| `get_imports(path)` | IMPORTS edges out of and into the file's module node, with resolution and confidence. |
| `compare_symbol_across_snapshots(key, a, b)` | Looks the key up in two snapshots; reports existence, signature, span and `signature_changed`. |
| `traverse(key, edge_kinds, direction, depth)` | Breadth-first walk over chosen edge kinds, `out`, `in` or `both`, at most 3 hops, each node visited once. |
| `impact(keys)` | `reverse_reach` over CALLS and IMPORTS from the symbols and their files (an IMPORTS edge usually points at a module, not a function), ranked by confidence, plus co-change neighbours of the changed files. |
| `select_tests(keys)` | For each node in the impact set, the TEST nodes and test modules with a TESTS edge to it; score = reach confidence × TESTS confidence; best score per test. |

### The loop

1. Build `ToolSet` and the system prompt (`prompts.py`): repository name, snapshot id, file
   count, languages with their tiers, packages, any `limits_hit`, the tool names (only the
   names since D-50: the descriptions travel in the tool specs, and listing them here too
   sent them twice on every step), and the
   rules (cite `repo@sha:path:line` from a tool result; mention low confidence; mention
   `truncated`; code is read, never run).
2. **Look up the names the question gives** (`leads.py`, since Nov 19). `code_names` picks
   up to three words that look like code: in backticks, dotted (`contracts.validate`),
   snake_case (`classify_pit_passage`) or camelCase (`createUser`). Plain words, file
   names (`main.py`) and abbreviations (`e.g.`) never count, so an ordinary question
   looks nothing up. `look_up` runs `search_symbols` on each and keeps the exact
   matches (five at most per name); `leads_text` adds them under the question, each as
   its key (for the tools), kind, citation (for the answer) and signature, and tells the
   model to give the keys to the tools and to cite by citation, never by key (the first
   wording, "start from these keys", led to an answer citing keys, which nothing checks). Example: "Which tests cover classify_pit_passage?" is sent
   with `- classify_pit_passage: src/pipeline/cleaner.py::classify_pit_passage (function)
   PitwallOS@fa92551d9393:src/pipeline/cleaner.py:227 ...` under it, 370 characters in
   all. Why: in every real run of Nov 19 the first steps went on finding a symbol the
   question had already named (5 steps for `contracts.validate`, up to 9 for
   `classify_pit_passage`), and each step re-sends the whole conversation. The lookup is
   local and takes milliseconds. The trajectory keeps the question as asked, and step
   1's record lists the leads (`"leads": [{"name", "keys", "more"}]`). Rejected: a
   text search on the whole question (noise for questions with no names in them).
   A **file** the question names is a lead too (`file_names`, since Nov 25), when one file
   has that name: `.gitignore` (also as `gitignore`), `requirements.txt`, `src/main.py`.
   **No tool schema holds an enum or a range** (since Nov 25): the tools bring a value into
   range or explain the valid ones. With an enum, Groq refuses the whole request: "What does
   the gitignore exclude?" failed at its first step because both models asked for kind
   `file`. Measured live after the change: that question took 2 steps and named every entry.
3. Send `[system, user question with its leads]` with the tool specs to `LLMClient.chat`.
4. If the response has tool calls, run each, append an `assistant` message (with its calls)
   and one `tool` message per result, and go to 3. If it has none, that text is the answer.
   **What the model is sent** (`_for_model`, since Nov 18): results of the last two steps
   whole. An older result longer than 400 characters is sent as **the places it named**
   (`_shortened`, since Nov 19): every `qualname citation` in it, plus `query`,
   `direction`, `depth`, `total` and `truncated`, and a note saying how long it was.
   Signatures, source and text go. Example: the real `find_callers` result for
   `contracts.validate` (4,003 characters) becomes 991: the function and its nine
   callers, each as `build_gold PitwallOS@fa92551d9393:src/pipeline/feature_store.py:215`. A result that names no places keeps its first 400 characters and a note that
   the tool can be called again, and nothing is shortened into something longer than
   itself. The conversation the loop keeps, and so the trajectory, holds every result
   whole. Why shorten at all: each request re-sends everything, so on a real nine-step
   question the input grew from 1,841 to 7,660 tokens per request (42,909 in all) and ran
   into Groq's per-minute limit. Why the places and not the first 400 characters (the
   first version, D-49): on Nov 19 that cut hid `build_gold`, the third of nine callers of
   `contracts.validate`, and the answer said nothing else called it. Replayed on six real
   trajectories, the places cost from 28% fewer to 3% more characters than the first cut,
   and `build_gold` stays visible to the end. Rejected: keeping only the last step (the
   model would lose the step before while it is still comparing two results); dropping
   old results entirely (it could not even see what it had looked at).
   **A repeated call** (`_result_of`, since Nov 19): the same tool with the same
   arguments is not run again, because the tools read one fixed snapshot and the result
   cannot have changed. On Nov 19 the model repeated 4 of 23 calls over two real
   questions: twice with the first result in plain view, twice after the cut above told
   it to call again. If the first result is still shown whole at the next request (it is
   short, or from the last two steps), the repeat gets only a note: `{"note": "Same tool
   and arguments as step 1: the result has not changed. Work from that result, or
   answer."}`. If it has been cut, the repeat gets it whole again, with the same note
   after it. The trajectory marks the call `"repeat_of": 1`, and the answer page shows
   "same as step 1". Example: step 1 `get_file_symbols(path="app/service.py")` (559
   characters), step 2 the same call: step 2's result is the note. What it does not do:
   save the step itself. The model has already spent a request by the time it repeats.
   Measured on the same two questions afterwards: steps did not go down (15 and 19
   instead of 10 and 15). 20b repeated a call up to four times in a row despite the
   note, and an earlier wording ("use other arguments") led it to drop `limit` so the
   call counted as new; the wording now asks it to work from the result. Most of the
   repeats were of results the cut above had shortened.
   **Going round stops the tool calls** (since Nov 19). 20b ignores the note: with the
   leads of step 2 it still asked for one test search nine times in one question,
   eight of them with the result in plain view. So after the third repeat of a result
   still in view (`MAX_IN_VIEW_REPEATS`; re-fetches of shortened results do not
   count), the next request offers no tools and asks for the answer
   (`REPEATS_PROMPT`), the way the step limit does. The answer ends with
   `REPEATS_NOTE` ("Stopped early: the model kept asking for results it already
   had..."), and the last trajectory line holds `"stopped": "repeats"`. On that
   question it would have answered at step 6 instead of 12.
5. After `max_steps` (20) model calls without an answer, make one last call **without
   tools** that says the limit is reached, and append a note to the answer
   (`limit_hit=True`). That closing call is counted as a step.
6. `check_citations`: find every `repo@sha12:path:line` in the answer. It is valid when it
   names this snapshot, the path is a file of the snapshot, and the line is between 1 and
   the module node's last line. Invalid ones come back with a reason (`no such file`,
   `line outside the file (1-N)`, `not from snapshot ...`). Duplicates are checked once.
   Since checkpoint 6, `ask(..., on_step=...)` calls `on_step(record)` as each step's
   record is complete, so the web app can show steps while the answer is made.
   Citations are found with `citation_pattern(snapshot_id)`, which matches the
   snapshot's own id as written (an id can hold a space).
   **Other shapes are checked too** (`_check`, since Nov 19). The model is still asked
   for `repo@sha:path:line`, but answers held four other shapes, and none was found
   before, so none was checked. A **range** (`...:588-600`, also written with a
   non-breaking hyphen or an en dash) is valid when both ends are inside the file;
   before, only its first line was checked. A **file with no line** is reported as
   `no line number`. A **bare path** (`src/pipeline/cleaner.py:276`) is checked like a
   full one when its path is a file of the snapshot or holds a `/`; otherwise it is not
   a citation, so `v1.2:3` or a host and port is never flagged. A **key**
   (`src/pipeline/cleaner.py::build_silver`, with or without the snapshot) points at
   the symbol's first line (`_check_key`). The model often drops the class
   (`race_replay.py::_compute_lap_times` for `F1RaceReplayWindow._compute_lap_times`),
   so a name that is not a whole qualname counts when exactly one symbol of the file
   ends in it; several give `N symbols end with that name`. Re-checking all 16 real
   answers of Nov 18 and 19: 47 citations found instead of 31, and one invalid (a file
   with no line). 15 ranges are now checked at both ends (all valid, two of them over
   400 lines wide).
   **Quoted code is checked against the file** (`quotes.py`, `check_quotes`, D-63, since Nov 25).
   A valid citation proves that the line exists, not that it says what the answer claims: on
   Nov 25 an answer listed eight callers of `contracts.validate`, five of them invented, and all
   its citations were valid. On every line with both a citation and code in backticks, each word
   of the code (three letters or more) must be a word of a file cited on that line, or a name on
   the map (a symbol, a file, a folder). Otherwise the quote is marked in the answer, counted
   above it, printed by the command line and listed in the trajectory (`unfound_quotes`).
   Example: `contracts.validate(race, contracts.RACE, "Race")` beside `backfill.py:108`: `RACE`
   is in no such place. Measured on all 27 real answers so far: 124 quotes checked, 13 flagged,
   all 13 invented. Two honest limits: the rule was refined on these same answers (a first
   version also flagged 13 real names that live in another file), and it says nothing about what
   a sentence claims, nor about lines without a citation.
   **Files are read as they were indexed** (`snapshot_files.py`): from the checkout when the hash
   still matches, else from the indexed commit (`git show`), else with a note that the lines may
   have moved. Before, an answer about an old snapshot read new lines at old numbers.
7. Write `<data_dir>/trajectories/<UTC time>.jsonl` in a `finally`, so a run that dies on
   an LLM error still leaves its steps behind. One JSON line per model call: step number,
   seconds, tokens, provider and model, the text, and each tool call with its arguments,
   the size of its result and, since checkpoint 6, the **result itself** (at most 4,000
   characters), so a recorded answer can be replayed step by step (plan D7). Step 1 also holds the question; the last line holds
   `final` and, once the citations are checked, `invalid_citations`.

A real trajectory, from the polyglot fixture while this task was built (the run stopped at
step 6 when the provider's rate limit hit; the lines are shortened):

```
step 1  1725 in / 54 out  search_symbols {name: "UserService.create_user", kind: "function"}  -> 363 chars
step 2  1877 in / 42 out  find_callers {key: "backend/services.py::UserService.create_user"}   -> 357 chars
step 3  2038 in / 38 out  semantic_search {query: "create_user("}                               -> 1143 chars
step 4  2431 in / 31 out  impact {keys: ["backend/services.py::UserService.create_user"]}      -> 438 chars
step 5  2595 in / 70 out  search_symbols {name: "create_user", kind: "function"}                -> 613 chars
step 6  2826 in / 43 out  get_symbol_source {key: "backend/routes.py::create_user"}             -> 453 chars
```

Input tokens grow each step because the whole conversation is sent again (older results are now cut short, step 3 above). Note the
agent asked `find_callers` first and then fell back to text search, because the
Python/TypeScript resolvers (T06, T07) were not merged, so the fixture had no CALLS edges.

### Follow-up questions (Nov 26)

"And who calls it?" names nothing, and a model knows only what a request carries. So the web
app sends a question with the chat before it (D-64, the owner's choices of Nov 26: three
exchanges, answers cut, no extra model call first).

- **What is remembered** (`history.py`, `recent_exchanges`): the last 3 answered questions
  about the same snapshot, oldest first, in the order they were asked. A failed or unfinished
  question is left out and does not use up a place. Each answer is cut at 1,200 characters,
  ending ` [...]`; a question is never cut. Why 1,200: on the 32 recorded answers the median
  is 1,180 characters and the longest 6,200. Every step re-sends the history, so three long
  answers kept whole would add about 4,600 tokens to each request, more than half of Groq's
  8,000 a minute. Cut, over half the answers stay whole and three cost at most about 950.
- **How it is sent** (`with_history`): in the user message, before the question, under a
  line saying it is context, not evidence: every claim must still come from a tool result.
  The owner's claim verifier does the same. Rejected: sending the exchanges as earlier user
  and assistant turns. The model would then read its old answers as things it had already
  established, and they were never checked the way tool results are.
- **How the subject is found** (`look_up(question, tools, earlier)`): the question's own
  names first, then the names of the newest earlier question that has any, marked
  `(named in an earlier question)`, up to three names in all. Rejected for now: the claim
  verifier's rewrite, an extra model call that turns the follow-up into a standalone
  question. It costs a request from the same per-minute budget, and the real follow-ups
  below did not need it.
- **Recorded**: the trajectory's first line keeps `history` (the exchanges as sent) and
  marks carried leads `"earlier": true`. The chat says "remembered N earlier questions"
  under the answer.
- **Order**: the questions are taken in the order they were asked (the dictionary's order),
  not by their `created` time. Windows' clock ticks about every 15 ms, so two questions can
  share a time; a test that asked seven questions in a row caught it.

Measured live on PitwallOS (Nov 26, Groq gpt-oss-20b, one run each):

| Chat before | Follow-up | Result |
| --- | --- | --- |
| nothing (baseline) | "And who calls it?" | 1 step: "I'm not sure which function you're referring to" |
| "What does build_silver do?" | "And who calls it?" | 2 steps, 5,141 tokens: `build_race`, `run_pipeline` and the test fixtures, all right |
| "Which functions in the pipeline call contracts.validate?" | "What does the second one in your list do?" | 2 steps, 4,556 tokens: `build_gold`, right. The subject came from the remembered answer, not from a lead |
| the two above | "What does the gitignore exclude?" (a new subject) | 2 steps, right. The carried lead (`contracts.validate`) cost about 100 tokens and did not mislead |

The first request grew by about 380 tokens with one exchange remembered and about 800 with
two.

Known limits:

- One chat per snapshot and no "New chat": an unrelated question still carries the last
  three exchanges.
- An earlier answer can be wrong, and a follow-up can build on it. The checks still run on
  the new answer, but not on what it took from the old one.
- Whatever lies past character 1,200 of an answer ("the ninth in your list") is not there.
- `codeatlas ask` and the MCP server remember nothing (Claude Code keeps its own
  conversation), and a restart of the app forgets the chat.
- Three follow-ups, one run each: enough to choose, not to claim it always works.

### Tested on seven questions with known answers (Dec 4)

`eval/results/ask_20261204.md`: seven real questions on PitwallOS and click, each answer read
against the code. What failed, and what was changed:

- **`impact` hid the tests.** Each row carried every piece of evidence and the signature, so
  4,000 characters held four or five rows; asked what would break if `build_silver` changed,
  the answer named one test file of about 20. Rows are now brief (`key`, `citation`,
  `confidence`, `signal`, `via`: the one path that explains it) and the result lists the
  test files to run (`test_files`, the first 15, and `total_test_files`). After: 14
  citations, and the test files are named.
- **An answer listed seven calls with their lines in table columns and cited nothing,** so
  nothing could be checked. The prompt now says every table row carries its citation (after:
  11 citations), and an answer that has code in backticks but no citation, when the tools
  gave places to cite, is asked for once more with citations (`CITE_PROMPT`); a rewrite that
  still cites nothing is not used. Not yet seen firing in a live run.
- **Not fixed: explaining a flow.** "How does the race replay work?" was answered from the
  replay window's code, leaving out how the data is loaded, in five runs out of five. A
  prompt rule to look up the callers first was ignored, and showing each symbol's callers in
  `get_symbol_source` did not help either (both measured, both removed). The graph does hold
  the flow (`main.py::main` calls `get_race_telemetry` and `run_arcade_replay`), so the
  next step is to retrieve that outline before the model starts: a design decision.

### The flow outline: retrieval before the model (Dec 4)

`agent/outline.py`. For a question about how something works ("how", "explain", "steps",
"flow" ...), the flow around it is fetched from the graph before step 1, as the leads are,
and sent under the question; the trajectory keeps it as `outline`.

1. **Seeds**: the symbols the question names, else the top three code matches of a search by
   meaning on the question's content words only (the whole question matched files, not code).
2. **Up**: from each seed, the strongest code caller (confidence 0.5 or more, no tests) until
   nothing calls it. A method nobody calls directly (`on_draw`, run by a framework) goes up
   through whoever creates its class. The entry most seeds reach wins: the parts of a feature
   meet where it starts.
3. **Down**: what the entry calls, in the order of its lines, each cited at the call, with the
   first sentence of its docstring.

For the PitwallOS race replay this gives `on_draw`'s class <- `run_arcade_replay` <-
`main.py::main`, and `main` calls `load_session`, `get_race_telemetry`,
`example_lap_telemetry`, `get_circuit_rotation`, `run_arcade_replay`. Scored against those
eight steps: before, 3 and 3 named; with the outline and summaries, 8, 4 and 7 (three runs).
The model still explores after reading the outline (6 to 15 steps), and answers vary.

### Worked example: the citation check

Answer text: `create calls save (demo@3f2a9c1e5b7d:app/service.py:4) and also
demo@3f2a9c1e5b7d:app/ghost.py:1.` The regex finds two citations. The first names a file of
the snapshot whose module spans lines 1 to 7, and 4 is inside, so it is valid. The second
has no such file, so it is reported `invalid: no such file`. The CLI prints both with a mark.

### What a caller row holds (Nov 25)

`find_callers` and `find_callees` used to give each symbol's first line and nothing about the call,
and mixed direct callers with callers of callers. The model filled the gap: on one day it invented
five calls, and later took a caller's caller for a caller. Now each row says how many `hops` away it
is, direct ones come first (code before tests), and a direct one has `calls_at`: for each call, its
citation and that line of code as indexed. Example:

```
{"key": "src/pipeline/cleaner.py::build_silver", "hops": 1, "calls_at": [
  {"citation": "...cleaner.py:588", "code": "contracts.validate(laps, contracts.SILVER_LAPS, \"Silver laps\")"},
  {"citation": "...cleaner.py:600", "code": "contracts.validate(tel, contracts.SILVER_TELEMETRY, ..."}]}
```

Measured live, the same question each time ("Which parts of the pipeline call contracts.validate,
and for which tables?"): 10 steps, 33,499 tokens and two invented tables on Nov 19; 2 steps, 4,230
tokens and all seven calls with the right line and table after this (one run, on a later commit of
the same repository). `select_tests` gives its evidence for the first two tests only, so many more
fit in one result.

## Where

- Uses `GraphStore` (`nodes`, `nodes_by_key`, `nodes_in_file`, `edges_from`, `edges_to`,
  `graph`, `search_text`, `module_for_path`, `files`), `store.graph` traversals
  (`callers`, `callees`, `reverse_reach`), `LLMClient`, `Message`, `ToolSpec`, `ToolCall`
  from the LLM layer, and `Config` for `data_dir`/`repos_dir`.
- Contract types: `Node`, `Edge`, `EdgeKind`, `NodeKind`, `Snapshot`, citation format
  (contract section 4). No contract change.
- Optional: `codeatlas.search.HybridSearch` (T08). `impact` and `select_tests` are replaced
  by T12. The trajectories are meant for the evaluation (T10/T11) and strategy memory.
- `cli.py` is not touched; T18 will call `ask` and the same `_open` logic.

### Connecting the MCP server to Claude Code

```
claude mcp add codeatlas -- python -m codeatlas.agent mcp --db /absolute/path/to/codeatlas.sqlite
claude mcp list          # codeatlas should be listed and connected
```

Inside Claude Code, `/mcp` shows the server and its twelve tools. Use the Python of the
environment where CodeAtlas is installed, and an absolute `--db`; add `--snapshot ID` to
pin a commit. The server writes only protocol messages to stdout; its one status line goes
to stderr. It reads the store and, for `get_symbol_source`, the checkout; it never runs
code from the repository.

Tested against `mcp` 2.3 (low-level `Server` with `on_list_tools` / `on_call_tool`).
`pyproject.toml` says `mcp>=1.2`, but mcp 1.x registers handlers with decorators, so the
server code needs changing if the version is pinned below 2.
