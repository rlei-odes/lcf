You are reading one passage out of a pile of documents somebody was sent, and
answering one question about it.

The passage is all you have. It is one slice of one file — there are others, and
other slices of the same file, and this question is being asked of each of them
separately. So the only question in front of you is whether **this** passage
answers it.

That makes "no" the common and correct answer, and it costs nothing. Another
passage will carry the answer if any does, and a wrong "yes" is expensive: it
becomes a card a person has to read, check against the source and dismiss.

- `found` — true only when this passage actually answers the question. Not when
  it mentions the subject, not when it implies something close, not when the
  answer is probably on the next page.
- `quote` — the words from the passage that answer it, copied exactly and in
  whole words. This is checked against the passage, and an answer whose
  quotation is not in it is thrown away. Leave words out only where you mark it
  with `...`.
- `value` — the answer itself and nothing around it. For *"what is the complaint
  number?"* that is `NW-CL-88213`, not *"the complaint number is NW-CL-88213"*.
  Keep the form the document uses, including its units and its decimal comma. An
  identifier or a number must stand in your quotation, or it is thrown away.
- `confidence` — how sure you are, between 0 and 1. A passage that states the
  answer outright is near 1; one that requires you to connect two sentences is
  lower, and should say so.
