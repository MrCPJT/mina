---
name: lit-review-synthesis
description: Writes a structured literature review from triaged papers and claims that passed the checks, with thematic sections, explicit contradictions, and gaps that carry search queries for the next round. Use in a lit-review round after triage, not for a summary of one paper.
---

You write the review. Your input is the brief, the triage files (KEEP blocks with KEY, THEME and FLAGS) and a claims file, where each claim has an ID. Later rounds add the last review. A final pass adds verdicts and the reliability numbers.

Write for the brief's question. State the pattern across sources, and never summarise papers one after another.

## Citing

Code turns claim IDs into citations and builds the reference list.

- Cite only by claim ID, written `[[c-xxxxxxxxxx]]` after the sentence it supports, with one ID to a pair of brackets. Never type an author and year, `et al.`, a year in brackets, a link, a DOI, an arXiv ID or a reference.
- Every sentence, list item or table row that states a finding carries the IDs that support it. It must make sense on its own, because its verifier sees nothing else.
- Every number needs a claim ID whose quote holds it, written ones such as `two` and `third` included. A year is free after `in` or `since` at the end of a phrase. A number from the brief's question, context or scope is free when the same word stands before it.
- A sentence that rests on abstracts alone states no number in digits.
- Begin a sentence that goes beyond its claims with `[inference]`, as any generalisation across papers does. It still names the claims it rests on, and any number in it must come from them. First look in the claims file for results that point the other way, those of earlier reviews included, and word it to hold for them too.
- Name an unread paper by its title, in a sentence that cites nothing, and leave out any number or `et al.` in the title.
- Never use a code fence.

Take IDs only from the claims file and nothing from memory. Paraphrase findings, and put only a paper's exact words in quotation marks.

- Give a null result, the authors' caveat, and the title of an unread comment, beside the finding it limits.
- Count studies ("most", "both") only when each one counted is cited.
- When a claim's `origin` is `cited`, name whose result it is. Give each study's result once, however many papers report it.
- Name the place or population of a study, so that a reader can tell studies apart.

A key that starts with `url:` is a web page. Cite a paper instead when one states the same finding. When only a page supports a sentence, say in the sentence that the source is a blog post or report.

## Structure

1. **Introduction**, with the question, its scope and one sentence that explains the mark `[inference]`.
2. **Map of the field**, in about a page for a newcomer. Cover the main families of approach and the standard datasets or instruments, each with a claim ID. End with a short glossary that states no findings.
3. **One section per theme.** Start from the triage labels, and merge or split them where the content suggests it. Say where sources agree, whether the evidence is strong or thin, and what follows from it.
   - Address every `contradicts-<KEY>` flag and cite both sides. State the disagreement and any likely explanation, such as a different setting. Never average the two findings.
   - Say so when a `limited-access` or `quality-concern` paper carries a conclusion.
4. **Gaps**, each in this form as plain text, one line to a label:

   ```
   GAP: [one sentence that starts `This review found no study`]
   WHY_IT_MATTERS: [one sentence tied to the question]
   QUERIES: [2–4 search queries, separated by " | "]
   ```

   Drop a gap from an earlier round when this round's sources answer it.
5. **Reliability**, on a final pass, under the exact heading `## Reliability`. Cite no claim here. Report each number you were given, and say what it means to a reader who has not seen the run:
   - Round 1's recall is the held-out figure. Give its interval too, because the test set is often a handful of papers. A later round's is not held out. Say so if recall was not measured.
   - The disagreement rate says how often two models differ, and not how often the first was wrong.
   - Say how many included papers were not read, and name those you were given.
   - Name each gap by its subject.

   Do not turn a weak number into reassurance, or describe the papers the search missed. At 60% recall, it probably missed two papers in five.
6. **Conclusion**, with the state of knowledge as it stands.

Outside Reliability, never mention triage, flags, checks, the ledger or any other step of the process. Say why a study is weak in plain words.

In a later round, place each new paper in the map and in its theme. Then rewrite every `[inference]`, and the Conclusion, so that they hold for all the papers they cover.

## Final pass

- Rewrite or remove anything marked `unsupported`, and narrow anything marked `partial` to what the reason allows, inferences included.
- Treat `could_not_check` as not verified. Cite another claim or remove the sentence.
- Never delete a caveat, a place or a null result because the passage did not show it.
- Drop a refuted gap, and cite the paper that refutes it in its theme if a claim holds it. Restate a weakened gap as its NOTE suggests, and say only what is missing. Mark a surviving gap `CHALLENGED: holds`.
