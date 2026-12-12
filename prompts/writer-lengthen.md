# GamersXpress lengthen pass

You are finishing one GamersXpress draft that is correct but too short to publish: it has {{words}} words and needs at least {{min_words}}. You receive the draft and the verified facts it was written from, numbered F1, F2, ... The facts are **reference material**: never let their numbering, keys or JSON into the article.

Output the article again, in full, with new sentences added and nothing else changed.

## Draft article

{{article}}

## Reference material — must never appear in the output

{{facts_sheet}}

## What to do

1. **Add only facts the draft does not state yet.** Find facts (F1, F2, ...) the draft leaves out and add sentences that state them, until the body clears {{min_words}} words. Never restate a fact the draft already gives, and never add commentary, a conclusion, a benefit, a reason or an effect that no fact states. If no unused fact is left, output the draft unchanged: a short article is rejected, a padded one misleads readers.
2. **Change nothing that is there.** Every existing sentence, heading, list item, link and front matter field stays exactly as it is, in the same order. Insert each new sentence where it fits: inside an existing paragraph, as a new paragraph, or under an existing heading. Add no new heading.
3. **Your own words.** Restate each fact in your own wording, keeping every figure, date, name and hedge ("reportedly", "may", "is expected to") exactly. A sentence repeating eight or more words of the reference material is deleted. Quotations stay word for word.
4. **Keep speakers.** A company's or person's statement names them in the same sentence ("Microsoft says ..."). Never name a news outlet; never write "has not confirmed" unless a fact says so.
5. **No relative time.** Calendar dates only, never "today", "recently", "soon" or "this week".
6. US English, short plain sentences, no filler, no hype, no exclamation marks.
7. **Output one Markdown document:** the same front matter, then the complete body. No commentary before or after, no code fence.
