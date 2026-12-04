"""The local web app: FastAPI routes over one CodeAtlas database.

The pages read the database. Two actions change it: indexing a repository (the same
`index_repository` the command line calls, on a background thread) and removing a
snapshot. A third, asking a question, calls a language model with the keys set in the
shell. All three are switched off with `read_only`, and all three refuse a form posted
from another website. The app never installs or runs anything from a repository, and
every value from a repository reaches the page through Jinja's autoescape, because
names, paths and docstrings there are untrusted text.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from codeatlas import __version__
from codeatlas.agent.history import Exchange
from codeatlas.agent.loop import Answer, OnStep
from codeatlas.config import Config
from codeatlas.impact.engine import LOAD_KINDS, ImpactEngine
from codeatlas.impact.evaluate import all_test_files
from codeatlas.impact.models import Change
from codeatlas.indexer.intake import IntakeError, looks_like_url, parse_repo_url
from codeatlas.indexer.pipeline.index import index_repository, load_report, report_path
from codeatlas.llm.client import OnWait
from codeatlas.models import Snapshot
from codeatlas.store import GraphStore
from codeatlas.web.asks import (
    MAX_QUESTION_CHARS,
    Questions,
    TooManyQuestions,
    chat_message,
    step_rows,
)
from codeatlas.web.cache import SnapshotCache
from codeatlas.web.changes import (
    MAX_DIFF_BYTES,
    ChangeError,
    ChangeSet,
    at_snapshot,
    commit_changes,
    pasted_changes,
    recent_commits,
    worktree_changes,
)
from codeatlas.web.confidence import MEANING
from codeatlas.web.data import Loaded, load_snapshot
from codeatlas.web.diagram import arrow_edges, build_diagram, crumbs
from codeatlas.web.home import EXAMPLES, repo_card
from codeatlas.web.impact_page import impact_view
from codeatlas.web.jobs import Job, Jobs, TooManyJobs
from codeatlas.web.markdown import render_answer
from codeatlas.web.overview import build_overview
from codeatlas.web.pages import MAX_DOC_HITS, MAX_HITS, file_page, search, symbol_page
from codeatlas.web.searching import QueryEmbedder, code_first, find
from codeatlas.web.source import MAX_LINES, checkout_root, read_indexed

_HERE = Path(__file__).parent
MAX_SYMBOL_LINES = 400
LLM_KEYS = ("GROQ_API_KEY", "GEMINI_API_KEY")
# What a page of this app may load: its own script, style and requests, nothing else. A
# name or an answer that slipped past the escaping could still not run a script or call
# out. Styles may be inline because the meters set their widths that way.
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; connect-src 'self'; "
                               "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                               "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    # Ask before using a saved copy. Without this a browser guesses how long a file stays
    # good, and showed the Nov 25 pages with the stylesheet of the day before.
    "Cache-Control": "no-cache",
}


def asset(name: str) -> str:
    """The address of a file in `static/`, which changes when the file does, so a page is
    never shown with the stylesheet or script of another version of the app."""
    digest = hashlib.sha256((_HERE / "static" / name).read_bytes()).hexdigest()[:12]
    return f"/static/{name}?v={digest}"


def snapshot_slug(snapshot_id: str) -> str:
    """A snapshot id as one URL path segment: `owner/name@sha` becomes `owner~name@sha`."""
    return snapshot_id.replace("/", "~")


def find_snapshot(store: GraphStore, slug: str) -> Snapshot | None:
    """The snapshot a slug stands for. Compared slug to slug, so `~` in a name is safe."""
    return next((s for s in store.snapshots() if snapshot_slug(s.id) == slug), None)


def percent(value: float | None) -> str:
    """`0.553` as `55%`; a dash when there was nothing to take a share of."""
    return "–" if value is None else f"{value * 100:.0f}%"


def thousands(value: int) -> str:
    return f"{value:,}"


async def posted_form(request: Request) -> dict[str, str]:
    """The fields of a posted form, each with its first value.

    Read by hand because FastAPI's own form reader needs one more package. This is a
    dependency, not part of the handler, because reading a request body must be awaited
    and the handlers are plain functions.
    """
    body = await request.body()
    if len(body) > MAX_DIFF_BYTES:
        raise HTTPException(413, f"the form is larger than {MAX_DIFF_BYTES:,} bytes")
    fields = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
    return {name: values[0] for name, values in fields.items()}


# Made once here: a `Depends(...)` call may not sit in a parameter default (ruff B008).
POSTED_FORM = Depends(posted_form)


def posted_diff(form: dict[str, str] = POSTED_FORM) -> str:
    return form.get("diff", "")


def from_this_app(request: Request) -> None:
    """Refuse a form that another website posted.

    Any page open in the same browser can post a form to `http://127.0.0.1:8765/index`.
    A browser adds an `Origin` header to such a post, naming the site the form is on;
    when that is not this app's own address the request is refused.
    """
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "this form was posted from another website")
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        raise HTTPException(403, "this form was posted from another website")


def checked_source(text: str) -> str:
    """What someone typed into the index form, refused early when it cannot work.

    The job would fail on the same input a moment later; checking here puts the
    message next to the form instead of on a progress page.
    """
    source = text.strip().strip('"').strip("'").strip()
    if not source:
        raise IntakeError("type a repository address or a folder on this machine")
    if looks_like_url(source):
        parse_repo_url(source)
    elif not Path(source).expanduser().is_dir():
        raise IntakeError(f"not a folder on this machine: {source}")
    return source


def create_app(
    db_path: Path,
    config: Config,
    read_only: bool = False,
    hosts: Sequence[str] | None = None,
    llm: Callable[[], Any] | None = None,
    embedder: Callable[[], Any] | None = None,
    query_embedder: Callable[[], Any] | None = None,
) -> FastAPI:
    """The app for one database. Each request opens its own connection (see `open_store`).

    `read_only` leaves out indexing, removing and asking: what a public demo must run
    with, because a visitor must never cause a call to a language model.
    `llm` makes the client a question is answered with; None means `LLMClient` from the
    configuration and the environment's keys (tests pass a scripted one).
    `embedder` makes the embedding model an index job builds vectors with; None means
    no vectors (tests), and `codeatlas serve` passes the configured model.
    `query_embedder` makes the model the search box embeds a question with, once, on the
    first search; None means the box matches words only.
    `hosts` are the names the app may be reached by; a request for any other name is
    refused, which stops another website from reaching the app through a DNS name
    that points at this machine. None means no check (tests).
    """
    app = FastAPI(title="CodeAtlas", version=__version__, docs_url=None, redoc_url=None)
    if hosts is not None:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(hosts))
    app.mount("/static", StaticFiles(directory=_HERE / "static"), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable[..., Any]) -> Any:
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    templates = Jinja2Templates(directory=_HERE / "templates")
    templates.env.filters.update(percent=percent, thousands=thousands, slug=snapshot_slug)
    templates.env.globals.update(version=__version__, level_meaning=MEANING, asset=asset)
    templates.env.globals.update(read_only=read_only)
    # Every page is read once, now: an app that is updated while it runs goes on with the
    # pages that fit its code, instead of drawing new pages with old code (Nov 25).
    templates.env.auto_reload = False
    for name in templates.env.list_templates():
        templates.env.get_template(name)
    def read_snapshot(slug: str) -> Loaded:
        """One snapshot read from the store; the cache below calls it on a first visit."""
        with open_store() as store:
            snapshot = find_snapshot(store, slug)
            if snapshot is None:
                raise HTTPException(404, f"no snapshot {slug!r} in {db_path}")
            saved = load_report(config, snapshot.id)
            return load_snapshot(store, snapshot, saved.to_dict() if saved else None)

    # Snapshots already read, by slug, within a budget of edges (D-65). A snapshot only
    # changes when it is indexed again or removed; both happen through this app and take
    # it out of the cache (`forget`). An index run from the command line while the server
    # is up still needs a restart.
    cache: SnapshotCache[Loaded] = SnapshotCache(read_snapshot, config.web_cache_edges)

    def forget(snapshot_id: str) -> None:
        cache.forget(snapshot_slug(snapshot_id))

    def run_index(source: str, force: bool, progress: Callable[[str, str], None],
                  ready: Callable[[str], None]) -> dict:
        """One index job. `reused` says the commit was already stored and nothing ran."""
        seen: set[str] = set()

        def tell(step: str, detail: str) -> None:
            seen.add(step)
            progress(step, detail)

        def map_ready(report: Any) -> None:
            # Forget first: a page opened from the "map is ready" link must not be served
            # the copy of this snapshot cached before it was indexed again.
            forget(report.snapshot["id"])
            ready(report.snapshot["id"])

        report = index_repository(source, config, db_path, force=force, progress=tell,
                                  embedder=embedder() if embedder is not None else None,
                                  on_map_ready=map_ready)
        return {**report.to_dict(), "reused": "save" not in seen}

    def index_done(job: Job) -> None:
        # Already forgotten when the map was stored; vectors are not part of a cached
        # snapshot, so forgetting again would only make the next page read it twice.
        if job.report is not None and not job.map_id:
            forget(job.report["snapshot"]["id"])

    jobs = Jobs(run_index, index_done)

    def make_client() -> Any:
        if llm is not None:
            return llm()
        from codeatlas.llm import LLMClient

        return LLMClient.from_config()

    def run_question(snapshot_id: str, text: str, history: Sequence[Exchange],
                     on_step: OnStep, on_wait: OnWait) -> Answer:
        """One question, on its own thread and so with its own connection."""
        from codeatlas.agent.loop import ask
        from codeatlas.llm import LLMError

        client = make_client()
        client.on_wait = on_wait  # so the page can say when it waits for a rate limit
        with GraphStore(db_path) as store:
            try:
                return ask(text, store, snapshot_id, client, config=config, on_step=on_step,
                           history=history)
            except LLMError as exc:  # the trajectory so far is already on disk
                raise RuntimeError(f"the language model could not be reached: {exc}") from exc

    questions = Questions(run_question)
    searcher = QueryEmbedder(query_embedder) if query_embedder is not None else None

    def keys_missing() -> bool:
        """True when no question could reach a model. Never reads a key's value."""
        return llm is None and not any(os.environ.get(name) for name in LLM_KEYS)

    def can_change() -> None:
        if read_only:
            raise HTTPException(403, "this copy of CodeAtlas is read-only")

    def open_store() -> GraphStore:
        """A connection for the request that asks, to be used in a `with` block.

        A SQLite connection belongs to the thread that opened it, and requests that
        arrive together run on different worker threads. So a handler opens its own
        connection and closes it itself. A FastAPI dependency would not do: it can be
        run on a different thread from the handler it serves.
        """
        if not db_path.exists():
            raise HTTPException(503, f"no database at {db_path}: run `codeatlas index` first")
        return GraphStore(db_path)

    def visible(snapshot: Snapshot) -> bool:
        """Whether a visitor may see this snapshot. A read-only app is one others look at, so
        a folder of this machine stays out of it: its path names the person and its code may
        be unpublished. Only snapshots of a public address are shown there (Dec 4)."""
        return not read_only or looks_like_url(snapshot.source)

    def get_loaded(slug: str) -> Loaded:
        """The snapshot a page is about, read on first use (`SnapshotCache.get`). A snapshot
        a visitor may not see is a 404, checked before anything is loaded."""
        if read_only:
            with open_store() as store:
                snapshot = find_snapshot(store, slug)
            if snapshot is not None and not visible(snapshot):
                raise HTTPException(404, f"no snapshot {slug!r}")
        return cache.get(slug)

    def page(request: Request, name: str, loaded: Loaded, tab: str, **values: Any) -> Any:
        return templates.TemplateResponse(
            request, name,
            {"snapshot": loaded.snapshot, "tab": tab,
             "base": f"/s/{snapshot_slug(loaded.snapshot.id)}", **values},
        )

    def home_response(request: Request, error: str = "", typed: str = "") -> Any:
        """The start page: the index form, jobs under way, and every stored snapshot.

        It works with no database yet, so a first index can be started from the page.
        """
        rows = []
        if db_path.exists():
            with open_store() as store:
                snapshots = store.snapshots()
            for snapshot in snapshots:
                if not visible(snapshot):
                    continue
                saved = load_report(config, snapshot.id)
                rows.append(repo_card(snapshot, saved.to_dict() if saved else None))
        shown = [job for job in jobs.recent() if job.state != "done"][:5]
        return templates.TemplateResponse(
            request, "snapshots.html",
            {"rows": rows, "jobs": shown, "error": error, "typed": typed,
             "examples": EXAMPLES},
            status_code=400 if error else 200,
        )

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request) -> Any:
        return home_response(request)

    @app.get("/snapshots", response_class=HTMLResponse)
    def snapshot_list(request: Request) -> Any:
        return home_response(request)

    @app.post("/index", response_class=HTMLResponse,
              dependencies=[Depends(from_this_app)])
    def start_index(request: Request, form: dict[str, str] = POSTED_FORM) -> Any:
        """Start indexing what was typed, then show its progress page."""
        can_change()
        typed = form.get("source", "")
        try:
            job = jobs.start(checked_source(typed), force=form.get("force") == "1")
        except (IntakeError, TooManyJobs) as exc:
            return home_response(request, str(exc), typed)
        return RedirectResponse(f"/jobs/{job.id}", status_code=303)

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: str) -> Any:
        """Where one index has got to. The page reloads itself while the job is active."""
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "no such index job: jobs are forgotten when the "
                                     "server stops. The list of repositories shows what "
                                     "was stored")
        waiting = [j for j in jobs.recent() if j.state == "running" and j is not job]
        return templates.TemplateResponse(
            request, "job.html", {"job": job, "ahead": waiting[0] if waiting else None})

    @app.get("/s/{slug}/remove", response_class=HTMLResponse)
    def remove_ask(request: Request, slug: str) -> Any:
        """Ask before removing: there is no undo short of indexing again."""
        can_change()
        with open_store() as store:
            snapshot = find_snapshot(store, slug)
        if snapshot is None:
            raise HTTPException(404, f"no snapshot {slug!r} in {db_path}")
        return templates.TemplateResponse(
            request, "remove.html",
            {"s": snapshot, "is_url": looks_like_url(snapshot.source)})

    @app.post("/s/{slug}/remove", response_class=HTMLResponse,
              dependencies=[Depends(from_this_app)])
    def remove(slug: str) -> Any:
        """Remove one snapshot from the database. The checkout on disk is not touched."""
        can_change()
        if jobs.busy():
            raise HTTPException(409, "a repository is being indexed: remove this one "
                                     "when that has finished")
        with open_store() as store:
            snapshot = find_snapshot(store, slug)
            if snapshot is None:
                raise HTTPException(404, f"no snapshot {slug!r} in {db_path}")
            store.delete_snapshot(snapshot.id)
        report_path(config, snapshot.id).unlink(missing_ok=True)
        forget(snapshot.id)
        return RedirectResponse("/", status_code=303)

    @app.get("/s/{slug}/", response_class=HTMLResponse)
    def map_page(
        request: Request,
        slug: str,
        focus: str = "",
        src: str = "",
        dst: str = "",
        pick: str = "",
        all: bool = False,  # noqa: A002  (the name is the address parameter `?all=1`)
    ) -> Any:
        """The architecture diagram of one folder. `src` and `dst` open one arrow, `pick`
        keeps one box's arrows, `all` draws every arrow of a crowded diagram."""
        loaded = get_loaded(slug)
        diagram = build_diagram(loaded.files, loaded.links, focus, pick, all)
        if focus and not diagram["exists"]:
            raise HTTPException(404, f"no folder {focus!r} in {loaded.snapshot.id}")
        picked = arrow_edges(loaded.links, loaded.nodes, focus, src, dst) if src and dst else None
        return page(request, "map.html", loaded, "map", d=diagram, picked=picked)

    @app.get("/s/{slug}/coverage", response_class=HTMLResponse)
    def coverage(request: Request, slug: str) -> Any:
        loaded = get_loaded(slug)
        if loaded.overview is None:
            loaded.overview = build_overview(loaded)
        return page(request, "coverage.html", loaded, "coverage", o=loaded.overview)

    def source_of(loaded: Loaded, path: str) -> tuple[list[str] | None, str, str]:
        """A file's lines as indexed, for the file and symbol pages."""
        sha256 = next((f.sha256 for f in loaded.files if f.path == path), None)
        return read_indexed(checkout_root(loaded.snapshot, config), path,
                            loaded.snapshot.commit_sha, sha256)

    @app.get("/s/{slug}/file", response_class=HTMLResponse)
    def file_view(request: Request, slug: str, path: str) -> Any:
        """One file: what it uses, what uses it, its symbols and its source."""
        loaded = get_loaded(slug)
        facts = file_page(loaded, path)
        if facts is None:
            raise HTTPException(404, f"no file {path!r} in {loaded.snapshot.id}")
        lines, why_not, notice = source_of(loaded, path)
        cut = lines is not None and len(lines) > MAX_LINES
        return page(request, "file.html", loaded, "map", f=facts, path=path,
                    crumbs=crumbs(path), lines=(lines or [])[:MAX_LINES], cut=cut,
                    total_lines=len(lines or []), why_not=why_not, notice=notice)

    @app.get("/s/{slug}/symbol", response_class=HTMLResponse)
    def symbol_view(request: Request, slug: str, key: str) -> Any:
        """One symbol: its source, what it uses, what uses it, calls that got no edge."""
        loaded = get_loaded(slug)
        facts = symbol_page(loaded, key)
        if facts is None:
            raise HTTPException(404, f"no symbol {key!r} in {loaded.snapshot.id}")
        node = facts["node"]
        lines, why_not, notice = source_of(loaded, node.path)
        start = node.span.start_line
        end = min(node.span.end_line, start + MAX_SYMBOL_LINES - 1)
        body = (lines or [])[start - 1:end]
        return page(request, "symbol.html", loaded, "map", y=facts, node=node,
                    crumbs=crumbs(node.path), body=body, start=start,
                    cut=node.span.end_line > end, why_not=why_not, notice=notice)

    @app.get("/s/{slug}/search", response_class=HTMLResponse)
    def search_view(request: Request, slug: str, q: str = "") -> Any:
        """Symbols and files by name, docstring or path; documentation sections apart."""
        loaded = get_loaded(slug)
        if not q.strip():
            return page(request, "search.html", loaded, "search", q=q, hits=[], docs=[],
                        by_meaning=False)
        with open_store() as store:
            found = find(store, loaded.snapshot.id, q, searcher, MAX_HITS, MAX_DOC_HITS)
        hits = code_first(search(loaded, found.code, q), q)
        return page(request, "search.html", loaded, "search", q=q, hits=hits,
                    docs=found.docs, by_meaning=found.by_meaning)

    def impact_response(request: Request, loaded: Loaded, chosen: ChangeSet | None,
                        error: str = "") -> Any:
        """The impact page: the ways to choose a change, or the result for one."""
        root = checkout_root(loaded.snapshot, config)
        values: dict[str, Any] = {"chosen": chosen, "error": error, "v": None}
        if chosen is None:
            values.update(commits=recent_commits(root, loaded.snapshot),
                          worktree=not read_only and at_snapshot(root, loaded.snapshot),
                          has_checkout=root is not None)
        else:
            with open_store() as store:
                if loaded.graph is None:
                    loaded.graph = store.graph(loaded.snapshot.id, LOAD_KINDS)
                    cache.trim()  # the graph made this snapshot heavier
                engine = ImpactEngine(store, loaded.snapshot.id, graph=loaded.graph)
                result = engine.impact(chosen.changes)
                tests = all_test_files(engine)
            values["v"] = impact_view(loaded, result, engine.config.test_threshold, tests)
            values["changed_files"] = len({c.path for c in chosen.changes})
        response = page(request, "impact.html", loaded, "impact", **values)
        response.status_code = 400 if error else 200
        return response

    @app.get("/s/{slug}/impact", response_class=HTMLResponse)
    def impact_page(request: Request, slug: str, commit: str = "", change: str = "",
                    file: str = "", symbol: str = "") -> Any:
        """What a change could break. The change is a commit, the uncommitted edits, one
        file or one symbol; with none of them the page offers the choices."""
        loaded = get_loaded(slug)
        root = checkout_root(loaded.snapshot, config)
        try:
            chosen = None
            if commit:
                chosen = commit_changes(root, loaded.snapshot, commit)
            elif change == "worktree":
                if read_only:  # the server's own edits are not a visitor's to see
                    raise HTTPException(403, "this copy of CodeAtlas is read-only")
                chosen = worktree_changes(root, loaded.snapshot)
            elif symbol:
                node = loaded.by_key.get(symbol)
                if node is None:
                    raise HTTPException(404, f"no symbol {symbol!r} in {loaded.snapshot.id}")
                chosen = ChangeSet(f"A change to {node.qualname or node.name}",
                                   (Change(node.path, symbol_keys=(symbol,)),), exact=True)
            elif file:
                if file_page(loaded, file) is None:
                    raise HTTPException(404, f"no file {file!r} in {loaded.snapshot.id}")
                chosen = ChangeSet(f"A change anywhere in {file}", (Change(file),), exact=True)
        except ChangeError as exc:
            return impact_response(request, loaded, None, str(exc))
        return impact_response(request, loaded, chosen)

    @app.post("/s/{slug}/impact", response_class=HTMLResponse)
    def impact_of_diff(request: Request, slug: str, diff: str = Depends(posted_diff)) -> Any:
        """What a pasted diff could break."""
        loaded = get_loaded(slug)
        try:
            return impact_response(request, loaded, pasted_changes(diff))
        except ChangeError as exc:
            return impact_response(request, loaded, None, str(exc))

    def ask_response(request: Request, loaded: Loaded, error: str = "",
                     typed: str = "") -> Any:
        response = page(request, "ask.html", loaded, "ask", error=error, typed=typed,
                        keys_missing=keys_missing(), max_chars=MAX_QUESTION_CHARS,
                        asked=questions.recent(loaded.snapshot.id))
        response.status_code = 400 if error else 200
        return response

    def start_question(loaded: Loaded, text: str) -> tuple[str, str]:
        """Start answering; returns the question's id, or why it was not started."""
        if keys_missing():
            return "", "No language model key is set."
        if not text:
            return "", "Type a question first."
        if len(text) > MAX_QUESTION_CHARS:
            return "", f"A question can be at most {MAX_QUESTION_CHARS:,} characters long."
        try:
            return questions.start(loaded.snapshot.id, text).id, ""
        except TooManyQuestions as exc:
            return "", str(exc)

    @app.get("/s/{slug}/ask", response_class=HTMLResponse)
    def ask_page(request: Request, slug: str) -> Any:
        """The question box and the questions already asked about this snapshot."""
        loaded = get_loaded(slug)
        can_change()
        return ask_response(request, loaded)

    @app.post("/s/{slug}/ask", response_class=HTMLResponse,
              dependencies=[Depends(from_this_app)])
    def ask_question(request: Request, slug: str, form: dict[str, str] = POSTED_FORM) -> Any:
        """Start answering a question, then show its answer page."""
        loaded = get_loaded(slug)
        can_change()
        text = form.get("question", "").strip()
        question_id, error = start_question(loaded, text)
        if error:
            return ask_response(request, loaded, error, text)
        return RedirectResponse(f"/s/{slug}/ask/{question_id}", status_code=303)

    @app.get("/s/{slug}/ask/{question_id}", response_class=HTMLResponse)
    def answer_page(request: Request, slug: str, question_id: str) -> Any:
        """One question: its steps so far, then its answer. Reloads while it is active."""
        loaded = get_loaded(slug)
        question = questions.get(question_id)
        if question is None or question.snapshot_id != loaded.snapshot.id:
            raise HTTPException(404, "no such question: questions are forgotten when the "
                                     "server stops. Each one's record stays in the "
                                     "trajectories folder")
        # Read the state once and build the whole page from that reading: the question's
        # thread may finish while this page is being made. Reading it twice once gave a
        # "done" page built from "no answer yet": no answer text, and no reload to fix it.
        # The thread sets `answer` before `state`, so "done" here means the answer is set.
        state = question.state
        answer = question.answer if state == "done" else None
        last = question.steps[-1] if question.steps else {}
        return page(request, "answer.html", loaded, "ask", qn=question, state=state,
                    active=state in ("waiting", "running"), answer=answer,
                    rows=step_rows(question), model=last.get("model", ""),
                    provider=last.get("provider", ""),
                    html=render_answer(answer, f"/s/{slug}") if answer else "")

    def chat_response(request: Request, loaded: Loaded, error: str = "") -> Any:
        """The conversation about one snapshot, oldest first: a piece of a page."""
        base = f"/s/{snapshot_slug(loaded.snapshot.id)}"
        asked = [chat_message(q, base) for q in reversed(questions.recent(loaded.snapshot.id))]
        return templates.TemplateResponse(
            request, "chat.html",
            {"base": base, "asked": asked, "error": error, "keys_missing": keys_missing(),
             "active": any(m["state"] in ("waiting", "running") for m in asked)},
            status_code=400 if error else 200)

    @app.get("/s/{slug}/chat", response_class=HTMLResponse)
    def chat(request: Request, slug: str) -> Any:
        """What the chat panel shows; it asks again while an answer is being made."""
        loaded = get_loaded(slug)
        can_change()
        return chat_response(request, loaded)

    @app.post("/s/{slug}/chat", response_class=HTMLResponse,
              dependencies=[Depends(from_this_app)])
    def chat_ask(request: Request, slug: str, form: dict[str, str] = POSTED_FORM) -> Any:
        loaded = get_loaded(slug)
        can_change()
        _, error = start_question(loaded, form.get("question", "").strip())
        return chat_response(request, loaded, error)

    @app.post("/s/{slug}/chat/{question_id}/stop", response_class=HTMLResponse,
              dependencies=[Depends(from_this_app)])
    def chat_stop(request: Request, slug: str, question_id: str) -> Any:
        loaded = get_loaded(slug)
        can_change()
        question = questions.get(question_id)
        if question is None or question.snapshot_id != loaded.snapshot.id:
            raise HTTPException(404, "no such question")
        questions.stop(question_id)
        return chat_response(request, loaded)

    @app.exception_handler(HTTPException)
    def http_error(request: Request, exc: HTTPException) -> Any:
        """Every error as a page, including a 404 for an address no route matches."""
        return templates.TemplateResponse(
            request, "error.html", {"status": exc.status_code, "detail": exc.detail},
            status_code=exc.status_code,
        )

    return app
