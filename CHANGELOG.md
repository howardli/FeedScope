# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.1] - 2026-12-13

### Fixed

- When the loaded content was exactly as tall as the viewport, the list or reading screen could not scroll at all, so scrolling — or moving the cursor to the last row with `End` / `↓` — never triggered loading more; only `Ctrl+N` did. Content that exactly fills the viewport now counts as not yet full, so one more batch is fetched and the view can scroll. (The same race made one reading-screen test fail on a slow CI runner.)
- Switching floors on the answer screen with `←` / `→` while the comments are still loading — or after its first load failed — crashed the whole TUI with `DuplicateIds`. The dimmed outgoing content still held the "loading comments" line and the incoming content mounted a second one with the same id; the status line is addressed by class now, like the rest of the body, and the case has its own test
- A first load that runs into a `429` (opening an answer's comments, or a question's detail) follows the same rate-limit protocol as scrolling: it enters the cooldown instead of only reporting a failure, `Ctrl+N` meanwhile just reports the remaining time instead of re-sending the request the site just rejected, and when the cooldown ends the first load is retried by itself if the screen is still in front
- Zhihu, Reddit and X now honour `Retry-After`. The in-page fetch of the channel tab used to return only the status code for a non-2xx response, so the cooldown of the three strictest sites was always the fixed 30 seconds; the header now travels back with the status and lands on the `SourceError`, as it already did for the httpx sources
- X: a `200` response that carries both `data` and a non-fatal `errors` array (a partial failure) is handed to the parser. It used to count as a rotten request shape: the tab was reopened, the shape re-harvested and — nothing new being found — the good data was thrown away
- Zhihu: an element that is not an object inside a page's `data` array is skipped instead of raising a bare `AttributeError` that failed the whole batch as an unnamed technical error (V2EX and HN already filtered; Zhihu's feeds, hot list, answers and comments now do too)
- Telegram: when the post number can no longer be read from `data-post` (the page format changed), the page that did parse is still shown and the next page reports it as a typed error with the "site may have changed" hint — before, a bare `ValueError` failed the channel's first screen outright
- The channel tab no longer leaks pages. `ChannelTab.reset()` (the X shape self-heal) closed nothing, leaving one x.com tab behind per harvest until the browser session ended, and the `evaluate()` self-heal could discard a page a concurrent call had just reopened
- Atomic writes use a per-process temp file name. Two processes writing the same file (two TUIs, or the TUI and `feedscope rss add`) shared `<name>.tmp`: one could move the other's half-written file into place, or lose its own update when the file had already been renamed away
- Scroll loading, four edge cases of the engine: a prefetch trigger arriving while a round is in flight is no longer dropped (the round re-judges with prefetch semantics once its batch has landed — the list used to sit still with the user one screen from the bottom until the next scroll); the first automatic batch after a new loader no longer waits out the interval left over from the previous loader; a `Ctrl+N` queued during a batch that then fails without a `429` is still carried out instead of being swallowed; and a `Ctrl+N` queued during a cooldown is dropped when the screen gets covered before the cooldown ends — nobody is watching, and `ScreenResume` requests again on the way back
- The resume position no longer stores the previous feed's selected item under a feed you have just switched to when you quit before the new selection is reported. Ids are shared between the RSS "all" feed and a single subscription, so the next start could land on an unrelated row; the mirrored selection now carries its feed and is only saved for that one
- Search strips the body text of the cached items once, while the index is built in the worker thread. Every keystroke used to strip the full RSS bodies of the whole corpus again on the event loop, which made the input box stutter on a large cache
- The link picker lists links whose quoted title contains parentheses (`[text](url "a (b) c")`); they were dropped from the list even though the body rendered them
- The hover highlight follows the mouse when the list scrolls or its rows change underneath a stationary mouse; it used to stay on the row that had scrolled away until the mouse moved
- A re-layout of a reading screen that fails mid-way (usually because the screen is closing) is still abandoned quietly, but is now logged at debug level so a swallowed render error leaves a trace

## [0.7.0] - 2026-12-12

### Added

- The main list fills the terminal and loads more as you scroll. The first screen is topped up automatically until the viewport is full (unless the feed simply has nothing more); after that the next batch is fetched as soon as the viewport's bottom edge comes within one screen of the loaded content — whether you get there with the wheel, `PgDn` / `End` or by moving the cursor down — and a taller terminal refills the same way. `Ctrl+N` stays as the manual exit: automatic loading stops after a failed or empty batch instead of hammering the source (a failure still shows its toast and status line; an empty batch stays silent), and the key retries; at the end of the feed it still answers "no more". The same applies under `F4` / a title filter: unread or matching rows are topped up until the screen is full, and a batch none of whose rows make it to the screen ends that attempt
- The reading screens load as you scroll too, with the same rules: the answers of a question and the comments of a thread are topped up until the viewport is full, the next batch arrives once you come within one screen of the end, and a taller terminal refills — no more pressing `Ctrl+N` floor by floor. The tail line of a reading screen now says so ("scroll or Ctrl+N for more …"); `Ctrl+N` remains the manual exit there as well (retry after a failed or empty load, "no more" at the end, and still the in-place retry while the first load has failed)
- Automatic loading is polite to the sites it reads. Follow-up batches are at least 1.5 seconds apart: once a batch has gone out, the next automatic one waits for the rest of the interval, so the top-up chain of a small-page feed and back-to-back triggers from holding `End` never page faster than one batch per interval. Not throttled: `Ctrl+N`, loaders that page through memory (RSS / Telegram "all", whole-document details), and the first follow-up batch right after a first load, which goes out at once so that the first screen is complete sooner. A `429` is understood as "slow down" rather than "failed": the toast and the status line (the tail line on a reading screen) say the source is rate limiting and loading is paused, nothing is sent during the cooldown — `Retry-After` when the site gives one, clamped to 5–600 seconds, otherwise 30 seconds — `Ctrl+N` pressed meanwhile only reports the remaining time and is carried out when the cooldown ends, and loading resumes by itself at that point if you are still near the bottom. A rate-limited batch no longer stops automatic loading the way a failure does; refreshing or opening another article starts clean, since its first batch has just been served
- The lists are virtualized: a row is data, not a stack of widgets, so a list costs the same no matter how long it is (appending 100 rows to a 5,000-row list takes about 4 ms; `Home` / `End` / page keys are instant). The favorites and search screens now list everything they have in one go instead of paging through it with `Ctrl+N`, and the "all" feeds of RSS and Telegram come in whole instead of 100 items at a time — so `End` reaches the true last item.

### Changed

- Internal: the codebase is re-layered so that every piece has one home and one dependency direction (zero behavior change; the full suite stays green throughout). `cli.py` only assembles and dispatches; each subcommand is one module under `feedscope/commands/` (`NAME` / `register` / `run`); login and subscription management moved to `feedscope/services/`; `core/source.py` is split into `core/errors.py`, `core/loaders.py` and the `Source` contract; the grab-bag `core/const.py` is dissolved into the modules that own each constant; atomic file writes live once in `core/jsonio.py`
- Internal: subscription management is plugin-shaped. A subscribable source implements three hooks on its `Source` (`subscription_input` / `check_subscription` / `probe_subscription`) and declares its copy keys; the manager screen's adapter is built from that declaration (`store_for`), so a new subscribable source no longer requires editing `services/`. OPML import/export lives in `services/opml.py`; the hand-written per-source add/remove/rename functions and the `_STORES` registry are gone
- Internal: login state is judged in one place. `Source.logged_in(cookies)` (overridable — Reddit decodes the `token_v2` JWT) backs the login gate (`require_login`), the login poll and the account screen; the untyped `login_verify` hook and the per-source `require_login` functions are removed
- Internal: every `parse.py` exposes `parse_*` entry points (X and Zhihu used to keep their whole API underscore-private); loaders all live in `fetch.py`, and `SliceDetailLoader.from_detail` takes the source label instead of needing a subclass per source. The favorites and search screens share one base (`LocalListScreen`) and the three copies of "step to the next readable item" are one function (`list_render.step_to`); the list widget reports resizes by message instead of importing the main screen, leaving no import cycles in the package; `ui/theme.py` is `ui/themes.py`, named after the directory it reads
- Internal: the test tree mirrors the source tree (`tests/core`, `tests/sources/<id>`, `tests/services`, `tests/commands`, `tests/ui`) with shared doubles in `tests/support/` and per-source `fixtures.py`; test modules no longer import each other, and the 1,127-line `test_parsers.py` is split per source
- Internal: the main screen family. `ui/screens/main.py` shrinks from 710 to 411 lines: loading and painting the feed (`_refresh` / Ctrl+N / paint / re-layout) moved into the collaborator `main_feed.FeedFlow`, and the resume position into `main_resume.ResumeTracker` — both created by the leaf screen, the way `ui/account.AccountFlow` already works. Each of the four inheritance layers now initialises the state it declares (position in `MainSetupScreen`, pane focus in `MainNavScreen`, row set and filters in `MainReadScreen`), the position-derived members moved up to the layer that owns the position, and the abstract hooks pointing down the chain went from eight to three rendering hooks. Key bindings and rendering are unchanged: every screen export (main list, detail, thread, favorites, search) is byte-identical to the previous version
- Internal: `scripts/screenshot.py` (872 lines, the largest file in the repo) is split by responsibility — `demo_sources.py` (the five offline demo sources and a shared `demo_environment()`), `rasterize.py` (SVG CJK-metric fix + headless Chrome rasterisation) and a 132-line driver whose `walk_screens` key sequence is now also used by `demo_gif.py` (which used to copy the sequence and reach into private names). The size budgets now apply to `scripts/` too
- Added `AGENTS.md`, a one-page handbook for contributors and AI agents: layering, invariants with the test that guards each, conventions, recipes for common tasks, file ownership for parallel work, and a per-module map. `tests/test_architecture.py` gained guards that keep all of it true: no import cycles, function-level imports allowlisted, no cross-module private imports, `parse_*` naming, the command-module contract, the test-tree mirror, size budgets and the module map
- Internal: scroll-to-load is one engine. `ui/scroll_load.ScrollLoad` owns the whole mechanics — measuring the scroll container, deciding whether one more batch is needed (`ui/layout.needs_more`), the in-flight marker, the halt after a batch that makes no progress, the capped top-up loop, the `Ctrl+N` manual exit and waiting for freshly mounted content to be laid out — and the main list (`FeedFlow`), the detail screen and the thread screen are merely hosts for it (each answering: can I load, am I exhausted, how tall is the content on screen, take a batch). The list widget and the reading body report to their screen with one pair of messages (`ViewScrolled` / `ViewResized`), handled under the same names on both sides. Before, the list kept its own copy of this logic and the reading screens paged by key only
- Internal: `SourceError` gained `retry_after` (the seconds from `Retry-After`, filled by `core/http.py`, which now also records `status` for every HTTP status error); loaders that page through memory declare `in_memory` so the engine can leave them unthrottled; the Zhihu comments loader lets a `429` through instead of swallowing it as an empty page; and the tail line of the reading screens (pause notice / end marker / loading hint) is chosen in one place, so a re-layout during a cooldown keeps the pause notice
- `Home` / `End` / `PgUp` / `PgDn` in the main list move the cursor instead of only scrolling the viewport. A page is one viewport with one row overlapping (so consecutive pages don't skip a row), `PgUp` is the exact inverse of `PgDn`, `End` lands on the last row — and `Enter` opens the row you can see under the cursor. Before, these keys left the cursor on a row off-screen, and `Home` / `End` animated for about a second.
- The scroll keys of the reading screens are instant (Textual's defaults animate `Home` / `End` for a second and page at 50 cells per second), and `End` sticks to the end: floors that arrive afterwards keep the viewport at the bottom until you scroll yourself.
- Switching articles with `←` / `→` on a reading screen keeps the article you were reading on screen, dimmed, until the next one has arrived, then swaps in a single frame — the screen used to go blank for the whole request. While a switch is in flight, the keys that act on the article on screen (favorite, copy link, open in browser, toggle read, pick a link, `Ctrl+N`, `Enter`) only say "content is still loading": the screen still shows the old article while the screen's fields already name the new one.
- Internal: the list is the self-painted `ui/virtual_list.py` (Line API, like Textual's own `OptionList`) and `ui/list_render.py` is the pure data-and-strip layer (`Row`, `layout_row`, `row_strip`); cursor stepping and unread scanning live on the list (`step_to`, `jump_unread`), and row heights have exactly one implementation for rows on screen and rows still being staged. The in-memory slicing of feeds (`SliceFeedLoader`) is gone together with the limitation that motivated it.

### Fixed

- Switching to a feed no longer makes the list shrink and grow back. On a feed whose pages are small (Zhihu's recommend feed returns 10 items per request) the cached list used to be replaced by the short first page as soon as it arrived — a full screen collapsing to a handful of rows — and then grow back one request at a time, the status line flipping between "loading more…" and the count on every batch. The fresh content is now fetched quietly until it fills the viewport and swapped in once: the cached list stays on screen until then (the status line keeps saying it is refreshing), and without a cache the screen shows "Loading…" until then. Same requests at the same pace, one visible transition instead of a crawl; this needs the row height before mounting, and it is the same function that lays out the mounted rows (`list_render.layout_row`), so the staged rows are line-for-line as high as the list will paint them. A failed or rate-limited batch during that fetch shows on the status line once the first screen is up, instead of being overwritten by the count. Reading screens are unchanged — the title and the first batch have to come up first there
- Scrolling to the end of a list or a reading screen shows right away that the next batch is on its way. Since batches are spaced 1.5 seconds apart, a batch triggered right after the previous one first had to wait out the interval — and the "loading more…" indicator used to wait with it, so the bottom of the page sat silent for over a second before anything happened (measured: indicator after 1.1–1.2 s, content after 1.5 s; now the indicator appears within 0.1 s). The main list also shows a dim "Loading…" line in the list area while a feed without a cache is being fetched for the first screen, instead of an empty pane
- The status line of the main list no longer flips to "loading more…" for every automatic batch while you are scrolling: an automatic batch writes it only once the viewport's bottom edge has reached the end of the loaded content — i.e. when you are actually waiting for it. While there is still a screen left to read, the count simply updates when the batch lands. `Ctrl+N` always shows it
- Resizing a detail or thread screen no longer races a batch that is still being fetched: the re-layout waits for the in-flight batch to land before it clears the screen, so that batch is neither lost nor mounted twice (reachable before by pressing `Ctrl+N` and resizing within the round trip; scroll-loading made it routine). The same guard keeps automatic loading from measuring a half-rendered screen — one that is being re-laid-out, switched to another article, or covered by another screen takes no batch — and "layout has finished" now requires every child to have a height: seeing the same height twice in a row was fooled by Markdown mounting its blocks in several steps, which fetched an unneeded batch
- A "load more" that finishes while a detail screen is open no longer overwrites the detail's title, and the status line shows the new count when you return to the list — it used to be left stuck on "loading more…" (reachable before by pressing `Ctrl+N` and opening an item within a second; automatic loading made it routine). The main screen now keeps its status line as a record and writes it only while it is in front, re-asserting it when a screen that covers it restores a stale title on the way out. Also on the main list: appending a batch under `F4` / a title filter rebuilds the rows in place instead of scrolling back to the selected row; the enabled-sources change in `F2` has no window in which a pending automatic load could record the old feed's items under the new feed's cache key (or crash when every source was disabled); and a rebuild in progress is no longer mistaken for a half-empty viewport, which would have fetched an unneeded batch on every `F4` toggle
- The search screen (`F6`) now behaves like the favorites list, which it shares its implementation with: marking a result as read from the list (`Ctrl+O`) clears its unread dot immediately instead of on the next rebuild; opening search with nothing indexed yet (no favorites and no cached lists) shows the "type to search" hint instead of a blank area; and the source / time / meta columns are sized from all matches up front. Everything else on these two screens looks as before, and so does every README screenshot
- Switching source and then feed quickly no longer ends in a "duplicate id" crash panel: the tab bar and the sidebar were rebuilt along two paths (directly when switching, through a coalescing scheduler after a fetch) that could interleave and mount a second set of items before the old ones had been removed. Both are now rebuilt only through their scheduler, and a refresh that is superseded before it starts no longer leaves Python's "never awaited" warning.
- A list that fits on one screen no longer wraps its titles two cells narrower than it could: the list reserves the scrollbar's two columns up front and now re-wraps at the real width when the scrollbar turns out not to be needed.

## [0.6.0] - 2026-11-26

### Added

- Restart resumes where you left off: the source, feed and selected item are saved on quit (and whenever an item is opened) in `state.json` under `last`, and the next start lands back on them. The item is located by id, so items that arrived above it in the meantime don't matter. A source that is no longer enabled or a feed that is gone falls back to the first source / feed; an item that has scrolled off leaves the list at the top
- Telegram channel posts carry the content the preview page shows but the parser dropped: forwarded posts start with a "Forwarded from …" line, posts that reply to another quote the replied message, link-preview cards (site / title / summary) render after the text, files and voice notes become `[file]` / `[audio]` markers with the file title, and polls render as the question plus its options with their percentages, followed by the poll type and the number of voters, and end with a `[poll]` link to the post, where you can vote

### Fixed

- Telegram albums lost all but their first item — a post with nine photos or videos showed a single marker. Every photo now gets its own `[image]` marker, and a post's videos collapse into one `[video N]` marker
- Telegram posts that reply to another post showed the *replied* message as their own title and body: the quote inside the reply header shares the body's class name, and the parser took the first match
- Telegram list titles showed raw HTML entities (`&#036;100,400`); they are decoded now
- Ordinary emoji in Telegram post bodies were wrapped in stray emphasis markers (`_**📖**_`), and inside a bold heading they broke the nesting: only custom emoji (the ones inside a `<tg-emoji>` wrapper) were collapsed to the character. The plain emoji wrapper is collapsed in bodies as well now — it is the common case (2,108 vs 442 occurrences in 59 sampled pages). List titles are unchanged

## [0.5.0] - 2026-11-24

### Added

- Local search (`F6`): searches every cached list and your favorites as you type — titles for all sources, bodies for RSS / Telegram — with zero requests. Title hits come first, each group newest first; ↑↓ picks, Enter opens the detail through the item's own source, and ←/→ plus `]`/`[` step through the results. This is the roadmap's "full-text search across locally cached items"
- Keyboard link following (`Ctrl+G`): the links in what you are reading (`[image]`, `[video]`, `@mentions`, the original article) are listed in order — ↑↓ pick, Enter opens in the browser. They used to be mouse-only (Textual renders them as click actions)
- The unread keys work where you read: `]` / `[` inside a detail load the next / previous unread article (newsboat's next-unread) and `Ctrl+R` marks the one being read as unread; `]` / `[` / `Ctrl+R` are also available on the favorites list
- Starring from a reading screen archives the detail you had loaded (body, answers and reply trees). When the original can later no longer be opened — deleted, offline, the source is gone — Enter on that favorite shows the saved copy with a notice instead of a dead end; the login-expired flow is unchanged (sign in to see the latest). Favorites saved before this keep working
- `feedscope doctor` now really checks the config. An unparsable `sources.toml` is a `FAIL` (it printed `[OK] … unreadable` and exited 0, while saves refused to write and pointed at doctor), and settings that would silently not take effect are listed one per line: unknown `language` / `timezone` values, unknown source ids in `enabled`, `hide` names matching no feed (subscription keys count as feed names), malformed `enabled` / `hide` / `feeds`, subscription entries without a url or with a non-text label, non-string `browser` / `clipboard`. Data files kept aside by the fix below are reported as a `[WARN]` reminder (a new non-failing state)
- New config keys `browser` and `clipboard`: the command used to open links (`%u` is replaced by the URL; default `webbrowser`) and the command used to copy text (reads stdin; default auto-detects `pbcopy` / `wl-copy` / `xclip` / `xsel` when a graphical session exists, then falls back to the terminal's OSC 52)
- JSON Feed subscriptions are now parsed: auto-discovery and the Accept header already accepted `feed+json`, but the parser only understood XML. `content_text` is rendered as paragraphs and `attachments` appear as links
- RSS / Atom enclosures (podcasts, video feeds) appear after the body as `[audio]` / `[video]` / `[file]` links instead of being dropped
- Relative URLs inside RSS bodies (images and links) are resolved against the entry's own page

### Changed

- CI runs on Python 3.11–3.15 (the classifiers now list 3.14 and 3.15; the suite passes on both ends) with least-privilege permissions, per-job timeouts and per-branch concurrency cancellation; the build job installs the wheel in a clean environment and smoke-tests it, and the release pipeline gained a test gate before anything reaches PyPI
- Coverage floor raised from 80% to 88% (measured ~92%): the browser session start-up path — the lowest-covered infrastructure at 60% — is now exercised through a fake Playwright module (94%)
- README no longer claims that Reddit moderator stickies are flagged `[置顶]`. That prefix was lost when the Reddit source moved to the HTML channel (8d3a87b), and the README screenshot was generated from a stub that hand-wrote it; the stub is now honest and the screenshot regenerated. Restoring the flag needs a real thread sample to confirm the markup
- During an in-app sign-in only the browser-backed sources (Zhihu / X / Reddit) are blocked: HN / V2EX / RSS / Telegram keep refreshing, and switching to a browser-backed source is refused with a hint instead of leaving the tab and sidebar highlight out of step with the list

### Fixed

- Subscription names were interpreted as Rich markup in the sidebar and in the list's source-tag column (`[AI] Weekly` showed as ` Weekly`; a name containing a closing tag raised `MarkupError`), and the same happened in the remove-subscription confirm dialog — which made such a subscription impossible to remove from the TUI — and in the add / remove / rename toasts. Plain-text outputs (dialog prompts, toasts, empty-state hints) are now `markup=False` by construction, and a new AST guard (`tests/test_markup_sinks.py`) requires every markup-enabled sink to be safe by construction or explicitly exempt with a reason
- `rich.markup.escape` does not escape upper-case bracketed words (`[AI]`, `[PDF]`, `[Discussion]`) although Textual's parser treats them as tags, so titles in the main list lost them. The UI now uses its own exhaustive `escape` (`feedscope.ui.markup`)
- The Reddit feed loader could issue requests without bound: the top-up loop only checked whether 20 *new* posts had been collected, so a load-after chain that looped or kept re-delivering seen posts never ended. Each load is now capped and a revisited URL ends the chain. Other non-2xx statuses (429 / 5xx) are translated into an error instead of being parsed as HTML and reported as "the site may have changed"
- A damaged `state.json` / `favorites.json` was overwritten in place by the next ordinary write (a single new star turned a library of saved items into one entry). A file that is readable but unparsable is now renamed to `*.corrupt-<timestamp>` first, never overwriting an earlier kept-aside copy
- Hand-written comments and custom keys *inside* a `[….feeds]` table were dropped by any save from the subscription manager, `rss rename` or `rss add`; the table is now merged in place, so the "preserved verbatim" promise holds inside the table too
- In-page fetches through the resident browser tab had no timeout (neither `fetch` nor `page.evaluate` times out): a stalled request waited forever while holding the browser session lock. They now abort after 30 seconds and report a timeout
- `Ctrl+O` ignored the result of opening the browser — on SSH or headless hosts the item was marked read and nothing happened; it now warns and points at `Ctrl+Y` and the `browser` setting. `Ctrl+Y` relied on OSC 52 only (not supported by macOS Terminal) while always toasting "copied"
- A second `feedscope` instance deleted the live Chrome profile lock of the running one (`drop_stale_locks` removed any existing lock), which led to two Chromes on one profile. The lock is now inspected: a lock owned by a live process on this machine refuses to start and names the pid. A second TUI instance on the same state is warned that the two will overwrite each other
- Switching sources while a sign-in was in progress left the tab and sidebar highlight on the new source while the list still showed the previous one, so Enter dispatched the old item through the new source
- Lazy-loaded images (`data-src` / `data-original`) linked to the placeholder instead of the real image
- The favorites status line escaped the title filter for a header that does not parse markup, showing stray backslashes
- Stepping through favorites across sources (←/→ in a detail opened from the favorites list) opened the next item through the *previous* item's source; the detail screen now resolves the source per item (search results get the same)

## [0.4.2] - 2026-11-23

### Changed

- README (both languages) restructured for scannability: a Quick start block and a "Why FeedScope?" section now lead, the feature list is grouped into Sources / Reading / Terminal-native, the keyboard-conventions paragraph became a list, a Roadmap section was added, and images switched to absolute URLs so the PyPI page renders them; previously undocumented keys (`Home`/`End`/`PgUp`/`PgDn`), env vars (`FEEDSCOPE_NO_PREWARM`, `FEEDSCOPE_SAMPLE_DIR`), exit-code conventions, and the browser-profile path holding login sessions are now listed, and `rss`/`favorites export`-to-stdout is spelled out

### Fixed

- Docs-vs-code drift from a full audit: the nonexistent "double Ctrl+C quits" fallback claim removed (Textual 8's Ctrl+C only hints at Ctrl+Q), the stray-key hint is correctly scoped to CJK input, the Linux log path written out explicitly, the favorites list ordering stated as by-star-time, the new-language copy base unified to `en.toml` across both READMEs and CONTRIBUTING, the language-following subcommand list completed, `wrap` re-homed to `ui/` in CONTRIBUTING's layout, and stale version strings dropped from the bug template and release doc

## [0.4.1] - 2026-11-22

### Fixed

- Twelve latent bugs from a full-project audit, each with a reproducing regression test: X detail paging could mount duplicate floors when the API re-delivered first-batch replies (their ids were never registered for dedup); X queryId self-heal was blind to mid-session rotations (harvest only fills gaps — the stale entry is now dropped before re-harvesting); X timeline dropped visibility-wrapped tweets (`TweetWithVisibilityResults`) as broken cards instead of unwrapping them like the detail path; the title filter broke row↔item alignment on `Ctrl+N` (unfiltered rows were appended raw while selection addressed the filtered set); `Ctrl+A` on a mixed list over-decremented the aggregate feed's unread badge for already-read items; a title filter containing `[` could crash or silently restyle toasts / empty hints / the status line (user input is now markup-escaped); a corrupt-but-salvageable `sources.toml` was silently rewritten down to a single managed key by any save (saves now refuse to write and point at `doctor`); a subscription label containing `{` crashed the sidebar (`t()` no longer format-strings passthrough user data); a concurrent `feedscope cache clear` could crash an in-flight refresh (LRU stat failures are tolerated); two concurrent fetches through a rebuilding channel tab leaked an orphan browser page (double-check inside the session lock); a subscription-manager exit via the shared cancel path hit a `NotImplementedError` landmine; a filter-toggle rebuild cancelled an in-flight refresh, leaving the status line stuck on "loading"
- Zhihu login-state detection no longer string-matches localized error messages: `SourceError` carries a structured HTTP `status` and the 401/403/404 translations key off it — a wording change in either catalog can no longer silently break re-login guidance
- `update_feeds` aborts atomically on a top-level scalar key conflict (previously it still ran the enabled-linkage and wrote, leaving "enabled lists the source but its feeds table was never written")
- `test_probe` no longer probes real sources when run in isolation (missing registration import let `probe.py`'s module-level import repopulate the cleared stub registry)

### Changed

- Dependency floors tightened to the tested baseline: `textual>=8.0` (the theme layer rides Textual 8's dataclass `Theme` semantics; `>=1.0` could resolve to versions that fail at startup), `hatchling>=1.27` (PEP 639 SPDX expressions)
- Internal convergence with zero behavior change (554 tests green throughout): HN/Reddit "N pts · N comments" meta assembly lives once in `core.display`; the coalesced busy/dirty scheduling, `/` filter dialog flow, row-dot update, and login-wall prompting each have a single implementation shared by the main and favorites screens; `F1` help, `Ctrl+N`/`Ctrl+O` bindings and the `_tui` cast are hoisted to their family bases — the favorites help page now lists `Enter`
- Docs drift cleaned: SECURITY.md no longer hardcodes a version line, CHANGELOG release links for 0.4.0/0.3.1 defined, the "every binding is non-printing" README claim now names the five ASCII keys, `cli.py` docstring and CONTRIBUTING list all seven subcommands, `.gitignore` covers `.mypy_cache/`

## [0.4.0] - 2026-11-20

### Added

- Time awareness in list rows: feeds that carry timestamps (RSS / Telegram / HN / V2EX / X) show a right-aligned relative-time column (`25m` / `4h` / `2d`, then `MM-DD` / `YY-MM`); sources without list timestamps (Zhihu hot) keep the old layout. A new `timezone` config key (IANA name; default stays Beijing UTC+8) renders every timestamp in the chosen zone
- `/` filters the current list by title (case-insensitive substring; empty input clears the filter, Esc leaves it untouched) — on the main list and the favorites list, composing with `F4` unread-only (both filters show a dedicated empty-state hint)
- `]` / `[` jump to the next / previous unread item, wrapping around the current feed (same keys as floor-stepping in reply layers); all-read gives a toast
- Self-diagnosis logging: every run writes a rotating log file (INFO by default, `--verbose` for DEBUG, `--log-file <path>` to relocate, subcommands mirror to stderr under `--verbose`) — fetch failures with tracebacks, self-heal fallbacks (X queryId re-harvest etc.) and login-detector errors all land there; `feedscope doctor` prints the location
- `F2` source manager: `,` / `.` nudges the highlighted source's position (numbers re-sequence instantly; untick-then-tick still moves to the end)
- Favorites list paginates (100 rows per page, `Ctrl+N` loads the next page; the status line shows how many are displayed) — thousands of favorites no longer freeze the screen on open
- CLI: `--version`, `feedscope cache [clear]` (report / wipe the derived list cache, lossless), `feedscope rss rename <key> <name>`

### Changed

- Saving from the TUI (first-run / `F2` / `Ctrl+L` / `Ctrl+T` / subscription changes) now round-trips `sources.toml` with tomlkit: hand-written comments, unknown keys and formatting survive verbatim and only managed keys change (previously the file was re-rendered from scratch, silently dropping them); the standard header comment is added only to newly created files
- Toolchain baseline: type checking runs mypy `strict` (src keeps zero `type: ignore`); lint rules extended with bugbear / pyupgrade / isort / simplify / ruff-natives

### Fixed

- The in-place "comments failed · Ctrl+N retry" hint never actually appeared: the status swap queried the widget id as a CSS selector (`cm-loading` instead of `#cm-loading`), killing the worker with `InvalidQueryFormat` — the failure state only showed up after a resize repaint
- The favorites screen could mount duplicate rows when a filter dialog dismissed into a resume rebuild (two `clear`/`extend` cycles interleaving); rebuilds now coalesce through a single scheduler

## [0.3.1] - 2026-11-10

### Fixed

- Zhihu details failed with a bare `HTTP 403` while lists kept working: once the stored login session expires server-side, the lenient v3 feed endpoints still serve the list but the v4 detail endpoints (question meta / answers feeds / comments) reject the stale session. Those endpoints now translate 401/403 into the login-expired flow, and the detail screen offers the same sign-in dialog as the list screen (persistent hint + `Ctrl+U` after declining); comment paging no longer swallows the session-expired signal either
- After any session-expired signal this run, `Ctrl+U` offers sign-in directly instead of logout: a stale-but-present login cookie keeps fooling the cookie-presence check, which previously turned the account dialog into a logout-first detour (sign out, then sign in again); the stale-session memory clears on successful sign-in or logout
- Closing the sign-in Chrome window (the red button / `Cmd+W` on macOS) left the app showing "login in progress" and blocking every refresh for the rest of the 3-minute wait: on macOS the Chrome process outlives its last window, so the polling never errors out; the login page's `close` event now ends the wait immediately with a clear "window closed" outcome
- A fully logged-out Zhihu showed a generic "fetch failed" at the list layer with no sign-in guidance: the channel tab's login-wall check raised the right signal, but the shared fetch primitive's generic exception wrapper demoted it to a plain error before it could reach the UI (the detail layer took a different path and worked); the wall's exception now passes through untouched, so the list refresh pops the same login dialog

## [0.3.0] - 2026-11-09

### Added

- Unread management: per-feed unread badges in the sidebar (recounted on refresh, decremented live as you read — reads from the favorites list decrement the home feed too), `F4` unread-only view (session toggle; read rows vanish instantly, newsboat-style), and `Ctrl+A` mark-all-read for the current feed with a light confirmation
- UI themes: `Ctrl+T` switches instantly (pure presentation, no restart) between the built-in `editor-dark` (the existing VS Code Dark+ palette) and a new `editor-light`; a new theme is one TOML file in `ui/themes/`, auto-discovered, with completeness pinned by tests
- `Ctrl+Y` copies the current item's link from the list, favorites, details or reply layers (reply layers copy the floor-direct link), and read items get a dimmed title so read/unread separates at a glance
- `F1` opens a keybinding help overlay — global section plus the current screen's keys grouped by task (navigation / content / read state / favorites / settings), auto-derived from the binding declarations so it never goes stale, with Textual's inherited dead bindings filtered out; with it in place the footer slimmed to just `F1` (plus `Esc` on reading/favorites screens), freeing a line of content on every screen

### Fixed

- Rapid back-to-back sidebar refreshes could crash with `DuplicateIds` (two rebuilds interleaving on Textual's async child removal); sidebar refreshes now coalesce — at most one rebuild runs, with at most one queued rerun
- All modal dialogs (language / theme / help / confirm / subscriptions) hugged the left edge: `ModalScreen` ships no default centering; fixed once in the shared modal base class
- Unread counts failed to decrement for entries recorded before the badge feature (no feed routing key), and for items living in two feeds at once (RSS/Telegram "All" plus the member feed — decrement only hit the first-seen feed): entries now carry a membership set and reads decrement every member feed

## [0.2.0] - 2026-11-08

### Added

- Read/unread state: the row-leading `●` marks an item unread and clears when you open it (Enter into detail, `Ctrl+O` to the browser, `←`/`→` article stepping in a detail); `Ctrl+R` toggles the current item; unread persists across refreshes and restarts in a plain-text `state.json` (item ids and timestamps only, no credentials, 10k-entry FIFO cap), while the "N new" count of first-seen items shows in the status line
- Favorites / read-later: `Ctrl+F` stars the current item from the list or while reading, `F3` opens the cross-source favorites list (newest first, Enter fetches latest comments from the original source); a full snapshot is stored in `favorites.json` so items stay readable after they leave the feeds, favorited entries are exempt from the read-state cap, and `feedscope favorites [export [file.md]]` lists / exports them as Markdown
- Source-tag column for mixed lists: the RSS / Telegram "All" aggregate streams label each row's origin (feed / channel name) in a dedicated left-aligned column instead of prefixing it into the right-aligned meta column, which made column edges ragged; the favorites list shows the item's source the same way (a favorited aggregate item shows its feed/channel name)
- Offline list cache: each feed is cached to its own JSON file (200 items per feed, 60 most recent feeds kept); startup and refresh paint the cache first (instant restarts), and a failed refresh keeps the old list on screen instead of clearing it — RSS / Telegram detail bodies travel with the cached list and read offline

### Fixed

- The unread dot was invisible on the selected row: the highlight background and the dot both use the editor blue (blue-on-blue). On a highlighted row the dot now follows the selection text color; in the sidebar-focused state (highlight suppressed, no blue band) it keeps the editor blue

## [0.1.0] - 2026-11-07

Initial release.

### Added

- Multi-source aggregation in one terminal UI (`Tab` to switch): Zhihu Hot / Recommend / Following, X For You / Following, Reddit Home / Popular / custom subreddits, Hacker News Front / New / Ask / Show, V2EX Hot / Latest, Telegram channel subscriptions
- RSS subscriptions: any RSS / Atom feed; site-homepage feed auto-discovery; OPML import (idempotent merge) / export; "All" stream merged by publish time with cross-feed dedup; conditional requests (ETag / Last-Modified) keep refreshes polite to sources
- Three-layer in-terminal reading (feed → detail → discussion) loaded per layer on demand; HN-style deep threads flattened to two levels with `@parent` prefixes preserving who-replies-to-whom
- Login loop: in-app Chrome QR / password login with auto-refresh on completion, `Ctrl+U` to switch accounts; session-revocation detection that never leaves you guessing (X 401 semantics, Reddit `token_v2` JWT local decode — zero network, zero forgery)
- Resident browser-tab data channels for Zhihu / X / Reddit: TLS, header order and cookies fully consistent with the login session; X GraphQL queryIds self-heal by harvesting the current deployment's JS chunks; Reddit rides the website's own HTML channel with self-healing client version
- Auto Grok translation for foreign-language X posts; media rendered as clickable `[图片]` / `[视频]` markers linking to originals
- Bilingual UI (中文 / English), per-language TOML catalogs; a new language is one new TOML file, auto-discovered, enforced by key-parity and no-hardcoded-copy tests
- Source manager (`F2`): enable sources on demand, per-source feed `hide` config, subscription managers for RSS / Reddit / Telegram
- Editor-inspired VS Code Dark+ theme; every keybinding is a non-printing key (works while an IME is active); top tab bar and sidebar are clickable
- Layout-change self-check: 0 items parsed → immediate "site may have changed" error; `feedscope probe` inspects all sources with raw samples saved to disk; `feedscope doctor` environment self-check; `feedscope rss` CLI for subscription management

[0.7.1]: https://github.com/howardli/FeedScope/releases/tag/v0.7.1
[0.7.0]: https://github.com/howardli/FeedScope/releases/tag/v0.7.0
[0.6.0]: https://github.com/howardli/FeedScope/releases/tag/v0.6.0
[0.5.0]: https://github.com/howardli/FeedScope/releases/tag/v0.5.0
[0.4.2]: https://github.com/howardli/FeedScope/releases/tag/v0.4.2
[0.4.1]: https://github.com/howardli/FeedScope/releases/tag/v0.4.1
[0.4.0]: https://github.com/howardli/FeedScope/releases/tag/v0.4.0
[0.3.1]: https://github.com/howardli/FeedScope/releases/tag/v0.3.1
[0.3.0]: https://github.com/howardli/FeedScope/releases/tag/v0.3.0
[0.2.0]: https://github.com/howardli/FeedScope/releases/tag/v0.2.0
[0.1.0]: https://github.com/howardli/FeedScope/releases/tag/v0.1.0
