# Summary

I wanted to have claude automations able to generate UI for an eink display I
have.  The display is powered by an esp32 so sending images or html to it
directly wasn't possible; instead, I had claude define a simple JSON markup
language for drawing content.  The esp32 hits a server every hour to fetch
the latest display.json file and render it.

To make this all work for Claude, I created an MCP server that provides some
tools for setting and previewing a display.json.  This runs as a single service
on some server in your LAN.  The MCP server listens on one port and the serving
of the current display.json happens on another.  The MCP server can then be
exposed with oauth (I used cloudflare) and connected to claude allowing any
updates it makes to be seen by the esp32 polling.

# Claude's wordy but correct overview

A 13.3" six-colour e-paper panel on the wall, and an MCP server that lets a
Claude session decide what it shows.

Claude publishes a few KB of JSON describing what to draw. The panel wakes
about once an hour, asks whether anything changed, and goes back to sleep —
usually without drawing, because an unchanged answer costs it a tenth of what
a redraw does. It runs for months on a battery.

<p align="center">
  <img src="docs/images/sample.png" alt="The sample document rendered: a dark header with the day, date and weather; a schedule with a timeline; a todo list; a footer stamp." width="480">
</p>

That is [`samples/display.json`](samples/display.json) — 58 ops, 4.6 KB, hash
`ab71629b1ca76ea6` — rendered by the same code the preview tool uses, and the
best thing to copy and edit. Every op in the vocabulary appears between it
and [`samples/sprite.json`](samples/sprite.json), the second sample, which
shows off pixel art drawn with the `sprite` op. A third,
[`samples/vocabulary.json`](samples/vocabulary.json), is a labelled page
built for the wall rather than for op coverage — a rounded rect and a
max-radius pill, mono block art and ligature-free text, a mirrored sprite,
a filled and an outlined `poly`, a thick circle outline and a thick line,
all eight activity icons at `md` and two of them at `xl` — the document
`docs/RUNBOOK.md` has you publish after flashing new vocabulary, to judge
what only the glass can show. The vocabulary itself is in
[`docs/SPEC.md`](docs/SPEC.md). The fourth,
[`samples/fonts.json`](samples/fonts.json), is the type specimen: every
family-style, Petrona at every size, the bare names, mono and both
decorations on one page -- publish it to judge the faces on the glass
(regenerate with `samples/gen_fonts_sample.py`).

## How it fits together

```mermaid
flowchart TB
    Claude["Claude session"]
    CF["Cloudflare Tunnel + Access"]

    subgraph host["one host on your LAN — one process, two listeners"]
        direction TB
        MCP["MCP listener · 127.0.0.1:8001/mcp<br/>authenticated, write"]
        Store["Store<br/>stamps meta.hash, persists to /var/lib/display-mcp"]
        Panel["panel listener · lan-ip:8080/display.json<br/>unauthenticated, read-only"]
        MCP --> Store --> Panel
    end

    EPD["e-paper panel · ESP32-S3 + 13.3in Spectra 6<br/>wakes hourly, deep sleep otherwise"]

    Claude -->|"set_display(doc)"| CF
    CF --> MCP
    Panel -->|"200 + document"| EPD
    EPD -.->|"GET, If-None-Match"| Panel

    style host fill:#f6f6f4,stroke:#999
```

Two listeners on deliberately different interfaces, because they have opposite
threat models. The **write** side is reachable from the internet and every
request carries a Cloudflare Access JWT that the app verifies itself. The
**read** side never leaves your network, is unauthenticated and serves one
static document — the worst case there is a neighbour learning your schedule.

Each listener binds exactly the addresses it is given. The shipped configs
give the panel the LAN address and the MCP endpoint loopback; choosing them is
the deployment's job, not something the service enforces.

## What a day looks like

```mermaid
sequenceDiagram
    autonumber
    participant C as Claude
    participant M as MCP listener
    participant S as Store
    participant P as panel listener
    participant E as e-paper panel

    rect rgb(246, 246, 244)
    Note over C,S: composing — no publish, no cost
    C->>M: validate(draft)
    M->>S: render + check
    S-->>C: warnings, if any
    C->>M: preview(draft)
    S-->>C: PNG (mixes flattened) + warnings
    end

    C->>M: set_display(doc)
    M->>S: validate, stamp meta.hash, write atomically
    S-->>C: hash, ops, bytes

    Note over E: ~an hour later, the panel wakes
    E->>P: GET /display.json, If-None-Match: "old-hash"

    alt nothing changed
        P-->>E: 304, no body
        Note over E: straight back to sleep — about 0.15 mAh
    else new document
        P-->>E: 200 + document + ETag
        E->>E: parse, execute the ops, 30 s refresh
        Note over E: about 1.5 mAh — ten times the cost
    end

    C->>M: status()
    M-->>C: published_at, first_fetch_at, recent_fetch_status
```

`status()` is how a session finds out whether the wall actually caught up.
`recent_fetch_status: 304` is the healthy steady state; a `200` on every wake
while the content looks identical means something is stamping a fresh hash
each time, and the panel is paying a full refresh for nothing.

### The hash is the whole design

`meta.hash` covers `bg` + `palette` + `ops` — deliberately **not** the whole
document, so a new `meta.generated` timestamp costs nothing. The same value is
the ETag. `Store.publish()` is the only thing that stamps it.

That is why the `fmt` op exists: its `{time}` and `{battery}` are substituted
at *draw* time and never appear in the document, so a footer clock does not
invalidate the drawing every minute. A clock in a plain `text` op would cost a
full refresh on every wake — roughly half the battery life.

## The pieces

| | |
|---|---|
| [`src/display_mcp/`](src/display_mcp/) | the service. `store.py` publishes and persists, `panel.py` serves the panel, `mcp_server.py` the ten tools, `auth.py` the Access JWT check, `render/` the previewer |
| [`firmware/`](firmware/) | the ESPHome project, and **the source of truth for rendering**. `display_list.h` is the on-device interpreter; where it and the Python renderer disagree, it wins |
| [`docs/SPEC.md`](docs/SPEC.md) | the document language and the contract between the two |
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | standing it up, seven steps, a gate on each |
| [`docs/PLAN.md`](docs/PLAN.md) | the design and why it is shaped this way |
| [`deploy/`](deploy/) | the systemd unit and `setup.sh`, which is idempotent and reversible |
| [`mount/`](mount/) | the printed bezel the panel hangs behind, in an ordinary picture frame |

**Ten MCP tools.** `set_display` publishes, `copy_display` republishes one
name's document under another (promoting a scratch draft to `default`
without resending the body), `preview` renders a PNG plus the
warnings, so a session can look before it commits, `validate` checks a draft, `get_display`
reads back what is live, `status` reports whether the panel collected it, and
`clear_display` takes a display down. `describe` returns the op vocabulary —
inks, mixes, fonts, icons, per-op fields — as one JSON object, and `guide`
returns the prose composing guide; both are read-only and take no
arguments, for a client that cannot reach resources or prompts. `swatches`
renders every ink and built-in mix as a labelled, flat-coloured chip — the
sheet is itself a valid document; pass `include_document=true` to get it as
a third block and `set_display` it, putting every named colour on the wall.
`compose_display` is a prompt carrying the op vocabulary and the six-ink
design rules, so a scheduled session does not need the spec pasted into it.

**Two renderers, one vocabulary.** The firmware draws the document on the
panel; `display_mcp.render` draws it as a PNG. They share 110 compiled
faces (ten family-styles at eleven font sizes), nineteen icons, six inks plus
twenty-one built-in two-ink mixes, and eight ops
— and nothing else, which is what keeps "what Claude previewed" and "what the
wall shows" from drifting. The wrap and truncate logic is differentially
tested between them. The one deliberate divergence is colour: the panel
dithers a mix as a 1 px checkerboard of two inks, and `preview` paints the
single colour that fuses to, because a checkerboard aliases to one of its
inks in any viewer that scales the image down. See
[`docs/plans/preview-flat-colour.md`](docs/plans/preview-flat-colour.md). Colour names, recipes and contrast ratios are in
[`docs/SPEC.md`](docs/SPEC.md).

## Running it

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
deploy/fetch-fonts.sh ./fonts        # Petrona, Instrument Sans, Karla, JetBrains Mono; once, gitignored
.venv/bin/pytest

DISPLAY_MCP_FONT_DIR=./fonts DISPLAY_MCP_STATE_DIR=./state .venv/bin/display-mcp
# panel: http://127.0.0.1:8080/display.json    mcp: http://127.0.0.1:8001/mcp
```

The preview needs the same faces the firmware compiles in, or it wraps text in
different places than the panel does — which defeats the point of previewing.

```bash
DISPLAY_MCP_FONT_DIR=./fonts .venv/bin/display-mcp-cli \
  render samples/display.json -o preview.png
```

A photograph can be a document too — one full-bleed `sprite` op, dithered
onto the six inks. `--subject` places an ellipse over each person;
`--background` is how much of the room outside them to replace, and
`--background-ink` is what with (by default, a pale version of the room's
own colour):

```bash
.venv/bin/display-mcp-cli photo family.jpg -o family.json \
  --subject 0.24,0.28,0.17,0.15 --subject 0.36,0.74,0.22,0.21 \
  --subject 0.71,0.47,0.18,0.20
```

To put it on a host, [`docs/RUNBOOK.md`](docs/RUNBOOK.md). The edge is a
Cloudflare Tunnel: `cloudflared` dials out, nothing listens on a public port,
and the host needs no address of its own.
