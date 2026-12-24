# Kids Story Publishing Pipeline

Three independent AI agents, one weekly cycle, 100% local and open source:

```mermaid
flowchart LR
    W["Agent W\nResearcher & Writer\nMon-Fri"] -->|"story-YYYY-MM-DD.md"| S[("story archive\ndata/stories/")]
    S --> J["Agent J\nWeekly Judge\nSaturday"]
    J -->|"winner-YYYY-WW.md"| P["Agent P\nKDP Producer\nSunday"]
    P --> B["book-YYYY-WW/\nEPUB + cover + images\n+ compliance report\n+ upload instructions"]
```

- **Agent W (Mon-Fri)**: searches the web for what is currently popular with 9-12
  year olds, avoids any theme used in the last 10 days, and writes one original
  **2,000+ word** contemporary middle-grade story with rich dialogue.
- **Agent J (Saturday)**: scores the week's five stories against a 10-criterion
  rubric (100 points), picks the winner, and records polish notes.
- **Agent P (Sunday)**: writes a character sheet, generates a **bright cartoon**
  cover plus 5 interior illustrations with Stable Diffusion (consistent protagonist),
  typesets a professional **EPUB 3**, runs a KDP compliance gate, and writes
  step-by-step upload instructions.

Everything runs on your Linux server with **Ollama** (local LLM) and **Stable
Diffusion XL** (free Hugging Face model). No cloud AI, no API costs for writing
and images. Optional free-tier search APIs (Tavily/Serper); with no key it falls
back to DuckDuckGo.

## Install

```bash
# 1. System prerequisites: Python 3.11+, git
sudo apt install python3-venv python3-pip
git clone <your repo> /opt/kids-story-pipeline && cd /opt/kids-story-pipeline

# 2. Virtual environment
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# 3. Ollama (local LLM server)
curl -fsSL https://ollama.com/install.sh | sh
ollama pull llama3.1:8b        # or a bigger model for better prose (qwen2.5:14b, mistral-nemo)

# 4. Configuration
cp .env.example .env            # add API keys if you have them (all optional)
nano config.yaml                # model, author name, style knobs

# 5. Verify the pipeline machinery (no model needed)
python run_agent.py test
```

> **GPU note**: Stable Diffusion XL is practical on a GPU (~10s/image). On CPU
> it still works but takes minutes per image. First run downloads ~7 GB of
> model weights to `~/.cache/huggingface`.

## Schedule

Two ways to schedule the agents — pick one:

### Option A: your Linux server (cron)

```bash
crontab -e          # then paste crontab.example (adjust the install path)
```

Default schedule (server local time): writer Mon-Fri 09:00, judge Sat 09:00,
producer Sun 09:00. A single `auto` command picks the right agent by weekday.

### Option B: GitHub (GitHub Actions, free on public repos)

The repo ships ready-made workflows in `.github/workflows/`:

| Workflow | Schedule | What it does |
| --- | --- | --- |
| Daily Story Writer | Mon-Fri 09:00 IST | installs Ollama + your model, runs the writer, **commits the story to the repo** |
| Weekly Story Judge | Sat 09:00 IST | scores the week, commits the winner record |
| KDP Book Producer | Sun 09:00 IST | illustrates + typesets + packages, **uploads the EPUB as a run artifact** you can download, commits the book record |
| CI | every push | offline self-tests (no model, no network needed) |
| Monthly Story Bundler | 1st of month 09:00 IST | assembles last month's winners into ONE anthology EPUB (the high-margin product), LLM-free |


To deploy:

```bash
# 1. push this project to a GitHub repo (public = free Actions minutes)
git init && git add . && git commit -m "pipeline v1.1"
git remote add origin git@github.com:<you>/kids-story-pipeline.git
git push -u origin main

# 2. required repo settings (Settings -> Secrets and variables -> Actions):
#    Secrets:  STORY_KEY (REQUIRED: any long random passphrase; encrypts the
#              story archive at rest - see "Public-repo safety" below)
#              TAVILY_API_KEY (optional; without it research uses DuckDuckGo)
#    Variables: OLLAMA_MODEL (default llama3.1:8b), BOOK_AUTHOR,
#               SD_MODEL_ID (default sd-turbo for CPU runners),
#               SD_STEPS (default 4)
#    Every workflow fails fast with instructions if STORY_KEY is missing.

# 3. test without waiting for the schedule:
#    Actions tab -> Daily Story Writer -> Run workflow
```

GitHub-specific notes:

- Actions cron is UTC, so 09:00 IST = `30 3 * * *` in the workflow files.
  GitHub may delay scheduled runs by a few minutes at busy times.
- Runners are CPU-only. The producer therefore defaults to **sd-turbo**
  (2GB, 4 steps) instead of SDXL. On a GPU server, set `SD_MODEL_ID` back to
  `stabilityai/stable-diffusion-xl-base-1.0` and `SD_STEPS` to 30.
- Stories are committed **encrypted at rest** (see "Public-repo safety" below);
  winner and book record markdown files are committed in plaintext, and each
  week's full book package (EPUB, cover, images) is downloadable from the
  Actions run artifacts (kept 90 days), never committed to the repo.
- GitHub disables scheduled workflows in repositories with no owner
  activity for 60 days - push something or re-enable occasionally.
- Ollama model downloads happen on every run (no cache). With a bigger
  model consider adding a Actions cache for `~/.ollama`.

## Commands

```bash
python run_agent.py write    --date 2026-12-22   # research + write one story
python run_agent.py judge                       # score this week, pick winner
python run_agent.py produce                     # illustrate + typeset + package
python run_agent.py auto                        # run whatever today needs
python run_agent.py export                     # decrypt archive -> plaintext backup
python run_agent.py test                        # offline self-test
```

All agents log to `data/logs/pipeline.log`.

## Data layout

```
data/
  stories/story-2026-12-22.md     daily story: metadata block + full text
  winners/winner-2026-W51.md      Saturday scores table + winner + polish notes
  books/book-2026-W51/            Sunday package:
      *.epub                       KDP-ready reflowable EPUB 3
      cover-kdp.jpg                1600x2560 portrait JPEG RGB cover
      illus-01..05.png             interior illustrations
      COMPLIANCE.md                automated KDP checklist results
      UPLOAD-INSTRUCTIONS.md       step-by-step KDP upload guide
```

## The monthly bundle (highest-margin product)

`python run_agent.py bundle` (scheduled by Monthly Story Bundler on the 1st):

- collects last month's winning stories from the winner records
- typesets them into one anthology EPUB with its own cover, per-story
  illustrations, linked TOC listing every story
- one delivery fee instead of four: at ~1-3 MB the fee is cents, and
  $4.99-$6.99 pricing in the 70% band earns ~$3.20-$4.60 per sale
- needs NO LLM: bundling is deterministic, so it is fast and cannot fail
  on a weak model; only the cover + missing illustrations are generated
- the UPLOAD-INSTRUCTIONS include the KDP series setup
  ("Contemporary Kids Stories") which drives binge-buying across titles

Strategy: weekly singles at $2.99 build visibility, reviews and series
ranking; the monthly bundle at $4.99-$6.99 carries the profit. Singles and
bundles coexist on KDP as distinct titles - standard practice for episodic
fiction - as long as each has its own title and description.

## Human-written style, enforced (the anti-AI-tell layer)

"Blindly AI-created style" is blocked by measurable craft gates:

- **AI-tell scan**: ~30 stock LLM beats are hard-blocked ("her eyes widened",
  "couldn't help but", "a shiver ran down her spine", "something in him
  shifted", "heart raced", "in that moment", "not just X but Y too"...)
- **Sentence burstiness**: human prose is uneven. If sentence-length
  variation falls below the floor, the text reads machine-made and is
  quarantined until the editor breaks the rhythm
- **Adverb economy** (-ly adverbs <= 2.5%) and **filler economy**
  (very/really/just/suddenly/actually <= 1%): forces strong verbs
- **Prompt-level craft rules**: concrete sensory detail, imperfect speech,
  no neat symmetry, no summarizing chapter-ending takeaways, never naming
  the emotion the reader should feel

## Reader psychology, built in (ages 9-12)

The writing prompts and quality gates are grounded in how middle-grade readers
actually read:

| Reading habit / psychology | How the pipeline enforces it |
| --- | --- |
| Short reading sittings (10-15 min); "one more chapter" | Chapters sized 250-1500 words (gated); cliffhanger beats required per chapter |
| Kids abandon slow openings within the first page | Chapter prompts demand opening inside the action, never weather/waking-up |
| Crave autonomy and competence | Protagonist must act and fail forward; adult rescue is banned in prompts and rubric |
| Emotional engines: fairness, friendship loyalty, fear of public embarrassment, proving themselves | Outline stage requires stakes the reader feels in their own life |
| Humor is oxygen | At least one light humor beat required per chapter |
| Resent moralizing; they smell preaching instantly | Editor prompt bans stated lessons; a deterministic scan blocks "moral of the story"-style lines |
| Show-don't-tell emotions | Prompts require body language and action, never labelled feelings |
| Readability window | Flesch-Kincaid ceiling (grade 9.5) + sentence rhythm gate (avg <= 22 words, none over 40, punchy short sentences) |
| Ruthless eye for continuity | Editor checks consistent names, traits and possessions |

## The quality system (no low quality ships, ever)

A fourth agent, **Agent Q**, enforces the publishing bar at three points:

1. **Writer gate (daily)**: after writing, every story passes deterministic checks
   (2000+ words, dialogue share, banned language, franchise characters, cliche and
   AI-tell phrase scan, repeated-phrase filler scan) and is scored against the
   10-criterion rubric. Below the `story_gate` (default 75/100), the editor model
   rewrites the weak criteria - up to `max_revisions` times - and the revision is
   kept only if the score actually improves. A story that still fails is saved
   with `Publishable: no (quarantined)`.
2. **Judge gate (Saturday)**: quarantined stories never enter the contest. Only
   stories at or above `winner_gate` (default 72/100) are eligible to win. If no
   story reaches the bar, **no winner is declared and no book is produced** - a
   quiet week instead of a bad book.
3. **Producer gate (Sunday)**: a professional proofread pass (mechanical errors
   only, length-guarded so it cannot rewrite), then the KDP compliance checklist
   below. If any check fails, the run exits non-zero: on GitHub the job shows red
   and nothing is committed or uploaded.

Tune the bar with `quality:` in `config.yaml`, or the `QUALITY_STORY_GATE` /
`QUALITY_WINNER_GATE` environment variables (GitHub repo variables work).

## Profit settings (file size = money)

At the 70% royalty tier Amazon deducts a delivery cost of about $0.15/MB per
sale (Amazon.com), so every megabyte of EPUB is a per-sale tax. The pipeline
is built to keep the file tiny:

- Interior illustrations are converted to **JPEG (quality 85)** - a 5-image book
  lands around 1-3 MB instead of 8-15 MB of PNGs
- A **file-size compliance gate** (10 MB hard cap) reports the exact delivery
  fee and the $2.99 70%-vs-35% royalty math for every book
- Upload instructions include the pricing ladder: $2.99 per weekly story,
  $4.99-$6.99 for monthly 4-story bundles, and the KDP Select / Kindle
  Unlimited trade-off (page-read income vs 90-day exclusivity)

## Public-repo safety: encrypted story archive

A public repo gives you free unlimited Actions, but KDP does not accept
content that is freely readable on the web, and git keeps every file
forever even after deletion. The pipeline therefore separates what is
public from what is not:

- **Story texts are encrypted at rest.** When the `STORY_KEY` secret is set,
  every `data/stories/story-*.md` file is written as an encrypted blob
  (HMAC-SHA256 keystream + integrity tag, pure stdlib). The agents decrypt
  transparently; nobody browsing the repo can read a single story.
- **Books stay out of the repo, and the artifact is sealed.** EPUBs, covers
  and illustrations are packed into a password-protected 7-Zip archive
  (AES-256, your STORY_KEY passphrase) before upload as a workflow artifact
  (90-day retention). Open it with 7-Zip on your PC. Only the small record
  files (`COMPLIANCE.md`, `UPLOAD-INSTRUCTIONS.md`, winner tables) are
  committed. Even during the artifact's lifetime, nobody without your
  passphrase can read the book.
- **Plaintext backups on demand.** `python run_agent.py export [DIR]`
  decrypts the whole story archive into a plaintext folder
  (default `story-backup-YYYY-MM-DD/`) for your local PC backup. On GitHub,
  the manual **Export Story Backup** workflow (Actions tab → Run workflow)
  does the same and hands you the backup as a sealed 7-Zip artifact, so
  plaintext stories are never public, even in transit.
- **Titles never appear on the public web.** No committed file, commit
  message, log line or artifact name ever contains a story or book title;
  all public records use story IDs (`story-YYYY-MM-DD`, `book-YYYY-Www`).
  The exact title lives only inside the encrypted story archive and inside
  the sealed artifact (`UPLOAD-INSTRUCTIONS.txt`). This keeps the book
  unsearchable by name before and after KDP publication.
- **KDP Select stays possible.** Because the manuscripts are not freely
  available anywhere, the 90-day Kindle Unlimited exclusivity option
  remains open to you if you want it.

Keep `STORY_KEY` safe: it is the only way to read old stories from the repo.
If you lose it, your plaintext exports are the only copy.

## KDP compliance, built in

- Cover auto-resized to Amazon's recommended **1600x2560 portrait JPEG, RGB, <50MB**
- Linked HTML **table of contents**, page-break chapters, no-indent first
  paragraphs, centered scene breaks, images that never split across screens
- Reading age **9-12**; no ISBN needed for eBooks
- Originality gate: scans for franchise characters and age-inappropriate language
- **AI-content disclosure**: text and images are AI-generated, so the copyright
  page and upload instructions both tell you to answer **Yes** to KDP's
  AI-generated content questions (required by KDP policy)

## Tuning quality

Better models write better prose. Recommended local models for creative work:
`qwen2.5:14b`, `mistral-nemo`, `llama3.1:8b` (minimum). Increase
`story.chapter_target_words` or `story.chapters` for longer books; the writer
verifies the real word count and expands short stories automatically.
Two quality knobs in `config.yaml` fight stock-phrase repetition on small
models: `ollama.repeat_penalty` (default 1.15; raise toward 1.2 if phrases
still repeat, lower to 1.0 if prose becomes weird) and the banned-phrase list
in `pipeline/qa.py`, which the revise loop and quality gates both enforce.

## License / responsibility

You own the output of this pipeline. You are the publisher of record on KDP,
including the required AI-content disclosure and any content review before
upload.
