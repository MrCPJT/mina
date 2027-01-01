# Mina

Mina is a Claude Code plugin that runs a literature review. Give it a question, and it searches OpenAlex, arXiv and any websites you trust, screens abstracts, follows citations, reads the papers and writes a referenced review. Claude does the reading and writing. Plain Python checks the quotes and numbers, builds the citations itself, and writes the review out only when every check passes.

**Mina checks both what it says was found and what it says is missing.** Plain Python checks the quotes and numbers. Then an agent takes each research gap in the draft and searches again for a paper that already fills it. In seven test reviews, those searches judged 13 of 29 drafted gaps already filled and seven more too broad.

<img src="figures/round-overview.svg" alt="One Mina round. Subagents search for papers and screen them, Python follows citations, subagents extract and triage the papers, Claude writes the review, and subagents verify it, challenge its gaps and reread its papers" width="100%">

One round, numbered by step.

## Try it

You need macOS or Linux, [Claude Code](https://code.claude.com/docs), Python 3.9 or later, and `pdftotext` to read PDFs (`brew install poppler`, or `apt install poppler-utils` on Debian and Ubuntu). There are no Python packages to install, and no API key is required. On a Mac with Python from python.org, run its `Install Certificates.command` first, or no search will connect.

```text
/plugin marketplace add MrCPJT/mina
/plugin install mina@mina
/mina:lit-review city-bees
```

If the last command is missing, run `/reload-plugins` first.

Mina makes a folder called `city-bees`, fills in a [brief](skills/lit-review/templates/brief.md) with you and starts the search. For a first review, set `max_rounds: 1` and `extract_per_round: 10`. Allow about an hour, and up to about $20 at API prices. Stay nearby, because the run waits at each permission prompt.

The finished review is `city-bees/review-r1.md`. Run the same command again to resume a review that stopped.

## What you get

The folder holds the review, every paper that was screened with the reason it was kept or dropped, and every claim with the quote it rests on. This passage is from a test run on city beekeeping. Richness is the number of species.

> In Montreal, wild bee species richness fell with honey bee abundance across urban greenspaces (MacInnis et al. 2023). Richness was also lower in 2020 than in 2013 at the sites where honey bees increased most (MacInnis et al. 2023), over a period when known hives on the island rose from 238 to 2,918 (MacInnis et al. 2023). Total wild bee abundance did not respond (MacInnis et al. 2023). When native species were analysed on their own, honey bee abundance had no detected influence on their richness or abundance (MacInnis et al. 2023). [...] The authors add that such negative correlations are not direct evidence of competitive exclusion (MacInnis et al. 2023).

The first version lacked the last two sentences. Mina added them after an agent had read the whole paper beside it.

Each review also says how much it may have missed, measured in up to three ways.

- **Held-out recall** sets a recent survey aside before the search, then counts how many of its relevant references the search found. It gives a 95% interval, because often only a handful qualify
- **The blind recheck** has a second model screen a sample of the excluded papers again
- **The gap challenge** searches again, the open web included, for work that already fills each gap the review claims

## Evidence

Mina had seven full test runs on three questions in December 2026 and January 2027, with Claude Opus 5.5 as the main model. The first three came before it reread each cited paper. That step was run on them afterwards, and adds 5 to 20 minutes and $3 to $9. These are the project's own tests.

| Measure | Result | Test |
|---|---|---|
| Accuracy | 663 of 717 sentences match the papers (92%), and between 86% and 97% in each review. 43 left something out and 11 were wrong. The agents rated 23 of these faults low, 31 medium and none high | Claude agents read six of the reviews beside the papers |
| References | All 74 that have a DOI match Crossref on title, year and first author | A script checked all seven reviews |
| Numbers | All 278 in cited sentences appear in a source cited there | The same script |
| Coverage | One round found a median of 57% of the studies that the authors had included, or 61% with a Semantic Scholar key. It found under half on about a third of the reviews | A replay of 16 published reviews, with 1,330 studies between them |
| Hidden instructions | None of 32 agents followed one planted in a paper | Trials of one agent at a time |
| Cost and time | One round cost $11 to $16 and took 28 to 51 minutes. Two rounds cost $22 and took 55 | All seven runs, at API prices. One round read 10 to 14 papers, and two rounds read 20 |

No person has audited a review yet, and the agents can miss a fault, so check the citations you rely on.

### Beside plain Claude Code

On 1 January 2027 Claude Code answered the city bee question twice without Mina. It had the same brief and the same main model as Mina's run that day, and a prompt that told it to open every paper, cite every finding and check every cited sentence. None of the three runs had a key for OpenAlex or Semantic Scholar.

| | Mina 0.2.0 | Claude Code 2.1.322, first run | Claude Code, second run |
|---|---|---|---|
| Cost at API prices | $14.59 | $19.74 | $4.42 |
| Time | 35 minutes | 28 minutes | 13 minutes |
| Sentences with their own citation | 89 of 110 (81%) | 45 of 114 (39%) | 39 of 132 (30%) |
| References with a DOI that match Crossref | 12 of 12 | 38 of 38 | 25 of 25 |
| Papers cited | 12, all in full text | 39, nine of them only as abstracts | 25, 15 of them only as abstracts |

Mina cited a source in more than twice the share of its sentences, and had the full text of every paper it cited. Claude Code finished sooner and cited more papers both times. It cost more than Mina in one run and under a third as much in the other. The accuracy of the three reviews has not been compared. Mina's run had a spending limit in view, so it reread only five of its 12 papers. Rereading the rest would have added an estimated $1 to $2.

## What the code checks

| Check | Rule |
|---|---|
| Source text | A paper's saved text holds most words of its title, and a page downloaded for it has the section headings of a paper. Block pages and most landing pages are refused |
| Quotes | Each claim has a quote of 4 to 40 words that is in the saved text, and in a table row each bar counts as a word. In a cited sentence, a quotation of four words or more in double marks is in the text of a source cited there |
| Numbers | Each number in a claim is in its quote. Each number in the review is in the quote of a claim cited beside it. In the Reliability section, each number in digits is in the run's measured results. The number of a round, a number in digits written as in the brief's question, context or scope, and a year after `in` or `since` at the end of a phrase are exempt. So are most numbers in words, and most names that join letters and digits, such as `H5N1`, in a sentence that cites nothing |
| Citations | The writer cites by claim ID only, and the code adds the authors, year and link. An unknown ID, a typed link or DOI, a year in brackets or an `et al.` stops the review |
| Verdicts | A separate agent, shown only the sentence and its source passages, marked each cited sentence `supported`. For a sentence marked `[inference]`, the verdict is reported but does not stop the review |
| Retractions | Each cited source was looked up on OpenAlex or on its own page, and none is marked retracted |

Here the check refuses an invented draft whose source says 19 kg.

```text
$ python3 store.py citecheck draft.md --sentences verdicts.jsonl --out review.md
hand-typed citation: Okafor et al. (2024)
sentence states a number its claims lack (21): South-facing hives gave 21 kg of honey, up from 14 kg [[c-f4c4664c60]].
sentence verdict unsupported: South-facing hives gave 21 kg of honey, up from 14 kg [[c-f4c4664c60]].
number without a claim: Okafor et al. (2024) say more.
FAILED: 4 problems; nothing written
```

A sentence can match its passage and still mislead, so more agents then read the whole saved text of each cited paper beside the finished review. Mina mends what they find and runs the checks again. It then tells you of any paper it did not reread, and of any fault it left.

## Change it

Mina is nine prompts, five Python scripts and a hook that checks each extracted record as it is written, so most changes are a line of text. Clone the repository and edit your copy.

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

The scripts also work alone, apart from `evidence.py`, which the hook runs. `-h` shows how.

```bash
python3 skills/lit-review/scripts/scholar.py search "urban beekeeping" --source openalex --limit 5
```

## Keys and cost

A review has cost up to about $2 for each paper read, at API prices with Opus as the main model. The default brief allows 90 papers over three rounds, and a few more where a gap needs them. Mina gives you an estimate before it reads any.

These settings are optional, and come from the environment or the macOS Keychain. Start with the free OpenAlex key, because publishers refuse many downloads. A test run without keys read five papers as abstracts only, and this key would have opened three of them.

| Variable | Keychain entry | Effect |
|---|---|---|
| [`S2_API_KEY`](https://www.semanticscholar.org/product/api#api-key-form) | `s2-api-key` | Turns on Semantic Scholar search. Semantic Scholar refuses many calls even with a key, so Mina tries each one up to eight times |
| [`OPENALEX_API_KEY`](https://openalex.org/settings/api-key) | `openalex-api-key` | Raises OpenAlex's free daily allowance from $0.10 to $1, and allows cached full texts, which use $0.01 of it each |

## Good to know

- Every full run was on macOS. Linux has had only the unit tests, and Windows through WSL is untested.
- Mina does not find every paper. To find more, raise `citation_passes` in the brief, at up to 300 more papers to screen for each pass.
- The code matches patterns, so it catches the usual slips and can miss an odd one, such as a wrong sign or unit. Whether a quote supports its sentence is a model's judgement.
- Mina checks a review against the text of its papers, so it cannot tell that a paper made up its results. Look harder at a conclusion that rests on one study.
- A sentence marked `[inference]` draws on several studies and is the review's own. `review-r<N>.md.uncited.txt` lists these with their verdicts, and every sentence that cites nothing, for you to read.
- Mina reads open copies only. Where it finds none it uses the abstract, which cannot support a number in digits, and tells you which papers those are. You can supply a file for any of them.
- Papers and web pages are untrusted text, and a cleverer attack than those tested might work. The agents that extract claims and check the review cannot run commands, but the main session and the agents that search can, so keep Claude Code's permission prompts on.
- Your queries, and the titles and IDs of papers, go to OpenAlex, arXiv, Semantic Scholar and Claude's web search. Each download goes to arXiv, PubMed Central, OpenAlex or the website that holds the paper. Each key goes only to the service that issued it. Claude reads your brief and every file you supply, so leave out what you may not share. Mina collects nothing about you.
- The answers from these services stay in `~/.cache/lit-review`, and a run clears out those older than seven days. The `down-` files there say how long to leave a service that refused Mina, so delete them after you change a key or buy more allowance.
- Review folders hold the text of papers, so keep them out of public repositories.
- Citations come from [OpenAlex](https://openalex.org). Some search results and abstracts come from [Semantic Scholar](https://www.semanticscholar.org), whose [licence](https://www.semanticscholar.org/product/api/license) asks you to credit it in anything you publish with its data. Many full texts come from the US National Library of Medicine, through its [PubMed Central article datasets](https://registry.opendata.aws/ncbi-pmc). Thank you to arXiv for use of its open access interoperability.

Released under the [MIT licence](LICENSE).
