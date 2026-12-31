# Mina

Mina is a Claude Code plugin that runs a literature review. Give it a question, and it searches OpenAlex, arXiv and any websites you trust, screens abstracts, follows citations, reads the papers and writes a referenced review. Claude does the reading and writing. Plain Python checks every quote, number and citation, and writes the review out only when they all hold.

<img src="figures/round-overview.svg" alt="One round of the review, from search, screening and citation chasing to extraction, triage, writing and checking" width="100%">

One round, numbered by step. *C* is the candidates, *I* the included papers, *S* the seeds whose citations are followed, *L* the ledger of every paper that reached screening and *k* the level of citation chasing, where 0 is the search. The gaps that a round finds become the next round's searches.

## Try it

You need macOS or Linux, [Claude Code](https://code.claude.com/docs), Python 3.9 or later, and `pdftotext` to read PDFs (`brew install poppler`, or `apt install poppler-utils` on Debian and Ubuntu). There are no Python packages to install, and no API key is required.

```text
/plugin marketplace add MrCPJT/mina
/plugin install mina@mina
/mina:lit-review city-bees
```

If the last command is missing, run `/reload-plugins` first.

Mina makes a folder called `city-bees`, fills in a [brief](skills/lit-review/templates/brief.md) with you and starts the search. For a first review, set `max_rounds: 1`, `extract_per_round: 10` and `snowball_levels: 0`, which turns citation chasing off. Allow about an hour, and up to about $20 at API prices. Stay nearby, because the run waits at each permission prompt.

The finished review is `city-bees/review-r1.md`. Run the same command again to resume a review that stopped.

## What you get

The folder holds the review, every paper that was screened with the reason it was kept or dropped, and every claim with the quote it rests on. This passage is from a test run on city beekeeping. Richness is the number of species.

> In Montreal, wild bee species richness fell with honey bee abundance across urban greenspaces (MacInnis et al. 2023). Richness was also lower in 2020 than in 2013 at the sites where honey bees increased most (MacInnis et al. 2023), over a period when known hives on the island rose from 238 to 2,918 (MacInnis et al. 2023). Total wild bee abundance did not respond (MacInnis et al. 2023). When native species were analysed on their own, honey bee abundance had no detected influence on their richness or abundance (MacInnis et al. 2023). [...] The authors add that such negative correlations are not direct evidence of competitive exclusion (MacInnis et al. 2023).

The first version lacked the last two sentences. Mina added them after an agent had read the whole paper beside it.

Claude agents have audited 495 sentences from four finished reviews against the papers. 466 held (94%), 24 left something out and 5 were wrong, none of them seriously. No person has audited a review yet, so check the citations you rely on.

Each review also says how much it may have missed, measured in up to three ways.

- **Held-out recall** sets a recent survey aside before the search, then counts how many of its relevant references the search found
- **The blind recheck** has a second model screen a sample of the excluded papers again
- **The gap challenge** searches again, the open web included, for work that already fills each gap the review claims

## What the code checks

| Check | Rule |
|---|---|
| Source text | The downloaded text of a paper has its title and reads like a paper, so block pages and landing pages are refused |
| Quote | Each claim has a quote of 4 to 40 words that is in the saved text |
| Numbers | Each number in a claim is in its quote. Each number in the review is in the quote of a claim cited beside it, or in the run's measured results. A year written as `(2019)`, or as `in 2019` at the end of a phrase, is exempt. So are numbers from the brief, and counts spelt out in an uncited sentence |
| Citations | The writer cites by claim ID only, and the code adds the authors, year and link. An unknown ID or a hand-typed citation stops the review |
| Verdicts | A separate agent, shown only the sentence and its source passages, marked each cited sentence `supported`. For a sentence marked `[inference]`, the verdict is reported but does not stop the review |
| Retractions | Each cited source was checked on OpenAlex or on its own page, and none is retracted |

Here the check refuses an invented draft whose source says 19 kg.

```text
$ python3 store.py citecheck draft.md --sentences verdicts.jsonl --out review.md
hand-typed citation: Okafor et al. (2024)
sentence states a number its claims lack (21): South-facing hives gave 21 kg of honey, up from 14 kg [[c-f4c4664c60]].
sentence verdict unsupported: South-facing hives gave 21 kg of honey, up from 14 kg [[c-f4c4664c60]].
FAILED: 3 problems; nothing written
```

A sentence can match its passage and still mislead, so more agents then read the whole saved text of each cited paper beside the finished review. Mina mends what they find and runs the checks again.

## Change it

Mina is ten prompts and five Python scripts, so most changes are a line of text. Clone the repository and edit your copy.

| To change | Edit |
|---|---|
| The question, criteria and limits of one review | `brief.md` in its folder |
| What an agent does, or the model it runs on | its file in [`agents/`](agents), and the line in the main skill that gives the screener a second model |
| The order of the steps | the main skill, [`skills/lit-review/SKILL.md`](skills/lit-review/SKILL.md) |
| How the review is written | [`skills/lit-review-synthesis/SKILL.md`](skills/lit-review-synthesis/SKILL.md) |
| Where it searches | `SOURCES` in [`scholar.py`](skills/lit-review/scripts/scholar.py), then the searches in `agents/paper-finder.md` and `agents/gap-challenger.md` |
| The checks | [`evidence.py`](skills/lit-review/scripts/evidence.py) for claims, [`store.py`](skills/lit-review/scripts/store.py) for the review |

Test your copy with `python3 -m unittest`, which also checks that every command in the prompts still parses. Some limits are repeated in a test or a prompt, so change them there too. Then load your copy from the folder where you want your reviews.

```bash
claude --plugin-dir path/to/mina
```

Each script also works alone, and `-h` shows how.

```bash
python3 skills/lit-review/scripts/scholar.py search "urban beekeeping" --source openalex --limit 5
```

## Keys and cost

A review has cost up to about $2 for each paper read, at API prices with Opus as the main model. The default brief allows 90 papers over three rounds, and a few more where a gap needs them. Mina gives you an estimate before it reads any.

These settings are optional, and come from the environment or the macOS Keychain. Start with the free OpenAlex key, because publishers refuse many downloads. A test run without keys read five papers as abstracts only, and this key would have opened two of them.

| Variable | Keychain entry | Effect |
|---|---|---|
| [`S2_API_KEY`](https://www.semanticscholar.org/product/api#api-key-form) | `s2-api-key` | Turns on Semantic Scholar search |
| [`OPENALEX_API_KEY`](https://openalex.org/settings/api-key) | `openalex-api-key` | Raises OpenAlex's free daily allowance from $0.10 to $1, and allows cached full texts, which use $0.01 of it each |
| `LIT_REVIEW_EMAIL` | `lit-review-email` | Gives the scholarly APIs a contact address, and turns on Unpaywall, which finds open copies |

## Good to know

- Mina has had four full test runs, all on macOS. Linux has had only the unit tests, and Windows through WSL is untested.
- The latest run did one round with no API key and no citation chasing. It screened 71 papers, read 10 and took 32 minutes. The largest screened 599, read 20 and took 55 minutes, before Mina began to read each cited paper again. That adds 5 to 20 minutes.
- Mina does not find every paper, and on a large topic it can miss most of them. To find more, add queries or raise `seeds_per_level` in the brief. Both mean more papers to screen.
- The code proves that a quote exists and holds the numbers. Whether it supports the sentence is a model's judgement.
- Mina checks a review against the text of its papers, so it cannot tell that a paper made up its results. Look harder at a conclusion that rests on one study.
- A sentence marked `[inference]` draws on several studies and is the review's own. `review-r<N>.md.uncited.txt` lists these with their verdicts, and every sentence that cites nothing, for you to read.
- Mina reads open copies only. Where it finds none it uses the abstract, which cannot support a number in digits, and tells you which papers those are. You can supply a file for any of them.
- Papers and web pages are untrusted text. In 32 trials of single agents, none followed an instruction hidden in a paper. A cleverer attack might work, and the agents have shell access, so keep Claude Code's permission prompts on.
- Review folders hold the text of papers, so keep them out of public repositories.

Released under the [MIT licence](LICENSE).
