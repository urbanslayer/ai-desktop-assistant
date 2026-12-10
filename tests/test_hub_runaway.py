"""RG1 pure detectors (docs/RUNAWAY_GUARD.md R1): hub/runaway.py.

Loop text trips by compression ratio AND by tail repeat; realistic long
replies (markdown lists, tables, fenced code with repeated lines, a
Sources: list) do not; the ceilings and the wall time trip with the
right reason on a fake clock.
"""
import zlib

import pytest

from hub import runaway as RG


def _ratio(text: str) -> float:
    return len(text) / max(1, len(zlib.compress(text.encode("utf-8"))))


# ── must trip ──────────────────────────────────────────────────────────────

def test_loop_trips_by_compression_ratio():
    g = RG.RunawayGuard()
    # one highly repetitive paragraph, fed in realistic delta sizes
    chunk = "the cat sat on the mat and the cat slept "
    trips_at = None
    for i in range(60):
        if g.feed(chunk) == RG.REASON_LOOP:
            trips_at = i
            break
    assert trips_at is not None, "repetitive text never tripped"
    assert g.chars >= RG.LOOP_MIN_WINDOW


def test_loop_trips_by_tail_repeat():
    g = RG.RunawayGuard()
    # diverse prose first (low ratio), then an 8-char token repeated 8x
    filler = ("It was a bright cold day in April, and the clocks were striking "
              "thirteen. The queue outside the bakery was already down the "
              "street, and the man behind the counter knew every face in it "
              "by name. Margery bought a loaf and walked home along the "
              "canal, past the boats kept dry for the winter. A heron stood "
              "on one leg in the shallows like a stitch in the grey cloth of "
              "the morning, and the bargee wrestled his boat against the "
              "current without a word to anyone. She thought about the letter "
              "on the table and the money in the tin beside it, and how little "
              "of either was enough for what she wanted that spring. ")
    assert len(filler) >= RG.LOOP_MIN_WINDOW
    for i in range(0, len(filler), 7):
        assert g.feed(filler[i:i + 7]) is None
    assert g.chars >= RG.LOOP_MIN_WINDOW
    token = "zzqtoken"          # exactly SUB_MIN chars
    tail = token * 8
    trips_at = None
    for i in range(0, len(tail), 5):
        if g.feed(tail[i:i + 5]) == RG.REASON_LOOP:
            trips_at = i
            break
    assert trips_at is not None, "tail repeat never tripped"
    assert g.tripped == RG.REASON_LOOP


def test_tail_repeat_needs_the_full_repeats():
    g = RG.RunawayGuard()
    filler = ("It was a bright cold day in April, and the clocks were striking "
              "thirteen. The queue outside the bakery was already down the "
              "street, and the man behind the counter knew every face in it "
              "by name. Margery bought a loaf and walked home along the "
              "canal, past the boats kept dry for the winter. ")
    for i in range(0, len(filler), 11):
        assert g.feed(filler[i:i + 11]) is None
    # 5 repeats of a 9-char token: below loop_repeats=6, ratio stays low
    tail = "abcdefghi" * 5
    for i in range(0, len(tail), 4):
        assert g.feed(tail[i:i + 4]) is None
    assert g.tripped is None


def test_content_ceiling():
    g = RG.RunawayGuard(max_reply_chars=500)
    assert g.feed("x" * 400) is None
    assert g.feed("y" * 200) == RG.REASON_CONTENT


def test_reasoning_ceiling():
    g = RG.RunawayGuard(max_reasoning_chars=300)
    assert g.feed("hmm ", reasoning=True) is None
    assert g.feed("z" * 400, reasoning=True) == RG.REASON_REASONING


def test_wall_time_with_fake_clock():
    now = [1000.0]
    g = RG.RunawayGuard(max_attempt_seconds=30, clock=lambda: now[0])
    assert g.feed("hello") is None          # starts the clock at 1000
    now[0] += 31
    assert g.feed(" world") == RG.REASON_WALL
    assert g.seconds() == 31.0


def test_wall_time_check_between_empty_chunks():
    now = [0.0]
    g = RG.RunawayGuard(max_attempt_seconds=10, clock=lambda: now[0])
    g.feed("a")
    now[0] = 11
    assert g.check() == RG.REASON_WALL


def test_guard_from_settings():
    assert RG.guard_from_settings(None) is not None
    assert RG.guard_from_settings({}) is not None
    assert RG.guard_from_settings(
        {"runaway_guard": {"enabled": False}}) is None
    g = RG.guard_from_settings(
        {"runaway_guard": {"loop_ratio": 9.0, "max_reply_chars": 77}})
    assert g is not None
    assert g.loop_ratio == 9.0 and g.max_reply_chars == 77
    assert g.loop_repeats == RG.GUARD_DEFAULTS["loop_repeats"]


def test_inspect_text():
    assert RG.inspect_text("Hello! How are you?") is None
    loop = ("blah blah " * 300)
    assert RG.inspect_text(loop) == RG.REASON_LOOP
    assert RG.inspect_text("q" * 30000,
                           {"runaway_guard": {"max_reply_chars": 100}}) \
        == RG.REASON_CONTENT
    assert RG.inspect_text(loop, {"runaway_guard": {"enabled": False}}) is None


def test_tool_arguments_count_toward_content_ceiling():
    # RG1 round 2: streamed tool-call argument text counts toward the
    # content ceiling (a model streaming endless gibberish into arguments
    # is stopped before wall time)
    g = RG.RunawayGuard(max_reply_chars=1000)
    assert g.feed_tool_arguments("q" * 400) is None
    assert g.feed_tool_arguments("q" * 700) == RG.REASON_CONTENT
    # the loop detector never runs on arguments: highly repetitive JSON
    # under the ceiling does not trip
    g2 = RG.RunawayGuard(max_reply_chars=100000)
    assert g2.feed_tool_arguments('{"k": "vvvv"}' * 400) is None
    assert g2.tripped is None
    # arguments do not feed the loop window: content deltas still judge
    g3 = RG.RunawayGuard()
    assert g3.feed_tool_arguments("zzqtoken" * 100) is None
    assert g3.feed("the cat sat on the mat and the cat slept " * 20) \
        == RG.REASON_LOOP


# ── must NOT trip: realistic long replies ─────────────────────────────────

MARKDOWN_LIST = """Here is the full rundown of what I found, senpai:

- Temperature in Gloucester is 7°C, feeling like 4°C before noon.
- The council meeting moved to Thursday at 3pm; the calendar holds it.
- The dentist reminder is still pending — say the word and I shift it.
- Groceries grew again: oats, soy milk, lemons, basil, the good biscuits.
- I finished two chapters of the loan book; the plot finally moves.
- The garden camera caught the fox at dawn, same as last Tuesday.
- Your sister's flight lands 18:40; I watch the boarding updates.
- The desk lamp battery sits at 61%; charge it before Friday.
- Tom's reply is drafted but unsent — it waits on your call.
- Rain should clear by noon, so the washing can go out again.
- The train was two minutes early, which never happens on the 8:12.
- I paid the library fines; the receipt is in the drawer by the kettle.
- The neighbours' cat keeps the hedge; it is faster than us both.
- Sunday's roast needs thawing by Saturday night, mind you.
- The wifi router reboots itself every night at 3; the logs say why.
- I watered the ferns before they left; they forgive me quickly.
- The post arrived: a catalogue, a card from Ana, and the bank letter.
- Marmalade season starts in January; the jars are washed and lined up.
- The bike pump lost pressure again; I shall borrow the garage one.
- She asked whether the shed key is still under the blue pot. It is.
- The chimney sweep booked for Monday wants the back gate unlocked.
- I found the spare key to the cottage behind the painting again.
- The allotment plot needs fencing before the goats find it.
- Grandma's recipe card says two eggs; the tin says three. I use two.
- The library holds my reservation; the cover is a heron, naturally.
- I fixed the wobbly table leg with the card and the tape, twice.
- The pharmacy has the cream in; it costs less than the bus fare.
- A starling sat on the fence for a long time, then did not.
- The oven takes twenty minutes longer than the book claims.
- I re-greased the hinge so the pantry door stops whistling.
- The village fete is in June; the stall money goes to the river trust.
- My read of the map says the footpath ends at the cattle grid.
- The kettle's thermostat clicks at 96; the manual says that is normal.
- I lent the ladder to the Millers; it comes back Thursday, promised.
- The hedgehog has not visited since the compost bin moved.
- A letter from the school asks about the trip; the form is in your bag.
- The soap dish cracked; the replacement is shaped like a boat.
- I counted the steps on the hill: 214 up, 214 down, one long breath.
- The garage door needs persuading, not pushing, above shoulder height.
- Winter coats are in the vacuum bag; the bag is under the bed.

That is everything on the list. Nothing urgent, nothing broken.
"""

TABLE = """| Item | Qty | Price | Note |
|------|-----|-------|------|
| Oats | 2 | 1.20 | whole grain |
| Soy milk | 1 | 1.85 | unsweetened |
| Lemons | 6 | 0.30 | each |
| Basil | 1 | 0.95 | fresh |
| Biscuits | 4 | 1.10 | the good ones |
| Lamp bulbs | 2 | 3.40 | warm white |
| Toothpaste | 1 | 2.10 | fluoride |
| Notebook | 3 | 1.50 | dotted |
| Pens | 10 | 0.20 | blue |
| Tape | 1 | 1.75 | clear |
| Marmalade | 1 | 2.60 | Seville |
| Rice | 5 | 0.45 | per bag |
| Curry paste | 1 | 1.90 | red |
| Coconut milk | 2 | 1.30 | tinned |
| Bay leaves | 1 | 0.60 | jar |
| Chilli flakes | 1 | 0.80 | small |
| Olive oil | 1 | 4.20 | dark bottle |
| Vinegar | 1 | 1.40 | cider |
| Honey | 1 | 3.30 | local |
| Bread | 2 | 1.05 | seeded |

Total comes to about 30, give or take the sale on the biscuits.
"""

CODE_BLOCK = '''```python
def load_config(path):
    with open(path) as fh:
        data = json.load(fh)
    return data

def save_config(path, data):
    with open(path, "w") as fh:
        json.dump(data, fh, indent=2)

def merge_config(base, extra):
    out = dict(base)
    out.update(extra)
    return out

def validate_config(data):
    for key in ("base_url", "model"):
        if not isinstance(data.get(key), str):
            raise ValueError(key)
    return True
```

The four helpers above cover the whole config flow: load, save, merge, validate. Each one is small enough to test on its own, and the validation step runs before anything is written to disk.
'''

SOURCES_LIST = """Sources:

- https://example.com/weather/gloucester — Met Office feed, retrieved today.
- https://example.org/news/local-council — the council minutes page.
- https://example.net/blog/recipe-oats — the oat recipe I linked you.
- https://example.com/travel/fn317 — the flight status page for FN317.
- https://example.org/wiki/foxes — background on the garden fox.
- https://example.net/shop/desk-lamp — the lamp's manual page.
- https://example.com/maps/canal-walk — the canal path map.
- https://example.org/food/marmalade — a Seville marmalade method.
- https://example.net/news/fete-june — the village fete announcement.
- https://example.com/trains/812 — the 8:12 service pattern.
- https://example.org/books/heron — the heron cover edition.
- https://example.net/garden/fencing — goat-proof fencing ideas.
- https://example.com/wiki/cattle-grid — what a cattle grid is, for the map.
- https://example.org/recipes/roast — the Sunday roast timing chart.
- https://example.net/homelab/router-3am — the nightly reboot thread.
"""

PROSE = ("It was a bright cold day in April, and the clocks were striking thirteen. "
 "The queue outside the bakery was already down the street, and the man behind "
 "the counter knew every face in it by name. Margery bought a loaf and walked "
 "home along the canal, past the boats kept dry for the winter. She thought "
 "about the letter on the table and the money in the tin beside it, and how "
 "little of either was enough for what she wanted. The river moved slowly, "
 "the way it does when the locks are closed, and a heron stood on one leg in "
 "the shallows like a stitch in the grey cloth of the morning. At the bridge "
 "she stopped to watch the bargee wrestle his boat against the current, and "
 "for a moment the whole day smelled of diesel and bread crusts. In the evening "
 "the wind came round to the south and the washing stayed dry, which the "
 "forecast had promised and the sky had not. She read by the lamp until the "
 "page went grey, then banked the fire and listened to the canal slap the "
 "timber, patient as ever.\n\n"
 "The following week brought the census, the rookery quarrel, and a box of "
 "mince pies nobody claimed. She answered the letter at last, in blue ink, "
 "and posted it with the week's shopping. The baker saved her a seat by the "
 "window, which is the highest courtesy the street offers.\n")


def test_realistic_replies_do_not_trip():
    for name, text in (("markdown list", MARKDOWN_LIST), ("table", TABLE),
                       ("code block", CODE_BLOCK), ("sources", SOURCES_LIST),
                       ("prose", PROSE)):
        g = RG.RunawayGuard()
        # feed in realistic delta sizes (a few chars per chunk)
        for i in range(0, len(text), 6):
            assert g.feed(text[i:i + 6]) is None, name
        assert g.tripped is None, name
        assert g.chars >= RG.LOOP_MIN_WINDOW, name


def test_fixture_ratios_are_sane():
    # the fixtures must sit well below the default loop_ratio of 4.0
    for text in (MARKDOWN_LIST, TABLE, CODE_BLOCK, SOURCES_LIST, PROSE):
        assert _ratio(text) < 3.5


def test_identical_sentences_do_trip():
    # RG1 round 2: a tail of N identical sentences IS the runaway loop
    # shape (a model repeating "I'm doing great this morning, thanks!"
    # forever must trip) — the sentence-repetition exemption is gone
    unit = "That is a perfectly fine sentence, senpai."
    text = "\n\n".join([" ".join([unit] * 12)] * 6)   # 72 copies, ~3100 chars
    g = RG.RunawayGuard()
    trips_at = None
    for i in range(0, len(text), 40):
        if g.feed(text[i:i + 40]) == RG.REASON_LOOP:
            trips_at = i
            break
    assert trips_at is not None, "identical sentences never tripped"
    assert g.tripped == RG.REASON_LOOP
    # short repeats are NOT exempt either: "OK. OK. …" x200 still trips by ratio
    g2 = RG.RunawayGuard()
    assert g2.feed("OK. " * 200) == RG.REASON_LOOP


def test_sentence_repeats_trip_without_exemption():
    unit = "Another perfectly ordinary sentence here."   # 42 chars
    # loop_repeats+ space-separated copies after prose: the window ends up
    # dominated by the repeats, so the ratio test trips
    g = RG.RunawayGuard()
    text = PROSE + " " + " ".join([unit] * 40)
    trips_at = None
    for i in range(0, len(text), 40):
        if g.feed(text[i:i + 40]) == RG.REASON_LOOP:
            trips_at = i
            break
    assert trips_at is not None, "space-separated sentence copies never tripped"
    assert g.tripped == RG.REASON_LOOP
    # the same copies back to back (no separator) trip by tail repeat
    g2 = RG.RunawayGuard()
    text2 = PROSE + unit * 6
    trips_at2 = None
    for i in range(0, len(text2), 40):
        if g2.feed(text2[i:i + 40]) == RG.REASON_LOOP:
            trips_at2 = i
            break
    assert trips_at2 is not None, "no-separator sentence copies never tripped"
    assert g2.tripped == RG.REASON_LOOP


# ── brain._attempt / _run hook (contract R2 + Tests) ───────────────────────

import types

from hub import brain as B


class _Delta:
    def __init__(self, content=None, reasoning=None, tool_calls=None):
        self.content = content
        self.reasoning_content = reasoning
        self.tool_calls = tool_calls


class _Chunk:
    def __init__(self, delta=None, finish=None):
        self.choices = []
        if delta is not None or finish is not None:
            self.choices.append(types.SimpleNamespace(
                delta=delta, finish_reason=finish))


class FakeStream:
    """A streaming response: iterates canned chunks, counts consumption,
    records close()."""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.consumed = 0
        self.closed = False

    def __iter__(self):
        for c in self._chunks:
            self.consumed += 1
            yield c

    def close(self):
        self.closed = True


class FakeCompletions:
    def __init__(self, *streams):
        self._streams = list(streams)
        self.calls = 0

    def create(self, **kw):
        i = self.calls
        self.calls += 1
        return self._streams[min(i, len(self._streams) - 1)]


class FakeClient:
    def __init__(self, *streams):
        self.chat = types.SimpleNamespace(
            completions=FakeCompletions(*streams))


def _loop_chunks(n=120):
    chunk = "the cat sat on the mat and the cat slept "
    return ([_Chunk(_Delta(content=chunk)) for _ in range(n)]
            + [_Chunk(finish="stop")])


def test_attempt_closes_looping_stream_early():
    stream = FakeStream(_loop_chunks(120))
    client = FakeClient(stream)
    with pytest.raises(B.RunawayReply) as exc:
        B._attempt(client, "m", [{"role": "user", "content": "hi"}], 0.8,
                   4096, {}, False, runaway={})
    assert exc.value.reason == RG.REASON_LOOP
    assert stream.closed, "the stream must be closed on trip"
    assert stream.consumed < 40, f"consumed {stream.consumed} of 121 chunks"
    assert exc.value.chars >= RG.LOOP_MIN_WINDOW


def test_run_makes_no_second_call_after_runaway():
    stream = FakeStream(_loop_chunks(120))
    client = FakeClient(stream)
    with pytest.raises(B.RunawayReply):
        B._run(client, "m", [{"role": "user", "content": "hi"}], 0.8, 4096,
               runaway={})
    assert client.chat.completions.calls == 1


def test_attempt_normal_reply_not_trip():
    text = PROSE
    chunks = [_Chunk(_Delta(content=text[i:i + 9]))
              for i in range(0, len(text), 9)]
    chunks.append(_Chunk(finish="stop"))
    stream = FakeStream(chunks)
    client = FakeClient(stream)
    out, finish, thought, calls = B._attempt(
        client, "m", [{"role": "user", "content": "hi"}], 0.8, 4096, {},
        False, runaway={})
    assert finish == "stop" and out == text and not thought
    assert not stream.closed


def test_nonstream_fallback_checks_final_text():
    # streaming fails (400 like a completion-only server) -> the plain
    # fallback runs; its looping text must trip the same detectors
    class Boom(Exception):
        pass

    class NoStreamCompletions:
        calls = 0

        def create(self, **kw):
            self.calls += 1
            if kw.get("stream"):
                raise Boom("streaming not supported")
            return types.SimpleNamespace(choices=[types.SimpleNamespace(
                finish_reason="stop",
                message=types.SimpleNamespace(
                    content="the cat sat on the mat and the cat slept " * 80,
                    reasoning_content=None, tool_calls=[]))])

    client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=NoStreamCompletions()))
    with pytest.raises(B.RunawayReply) as exc:
        B._attempt(client, "m", [{"role": "user", "content": "hi"}], 0.8,
                   4096, {}, False, runaway={})
    assert exc.value.reason == RG.REASON_LOOP
    assert client.chat.completions.calls == 2


def test_finish_length_degenerate_does_not_double_retry():
    # non-stream fallback returns looping text with finish=length:
    # RunawayReply propagates, no second model call
    class Boom(Exception):
        pass

    class Completions:
        calls = 0

        def create(self, **kw):
            self.calls += 1
            if kw.get("stream"):
                raise Boom("no streaming")
            return types.SimpleNamespace(choices=[types.SimpleNamespace(
                finish_reason="length",
                message=types.SimpleNamespace(
                    content="blah blah blah " * 200,
                    reasoning_content=None, tool_calls=[]))])

    comp = Completions()
    client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=comp))
    with pytest.raises(B.RunawayReply):
        B._run(client, "m", [{"role": "user", "content": "hi"}], 0.8, 4096,
               runaway={})
    assert comp.calls == 2   # the failed stream + the plain fallback only


def test_finish_length_normal_still_doubles_retry():
    # existing behaviour kept: empty reply + finish=length -> one retry at
    # double the budget, which answers normally
    empty = FakeStream([_Chunk(_Delta(content="")), _Chunk(finish="length")])
    good = FakeStream([_Chunk(_Delta(content="All done! ")),
                       _Chunk(finish="stop")])
    client = FakeClient(empty, good)
    text, calls = B._run(client, "m", [{"role": "user", "content": "hi"}],
                         0.8, 100, runaway={})
    assert text == "All done! "
    assert client.chat.completions.calls == 2
    assert client.chat.completions._streams[1] is good


def test_attempt_stops_on_huge_tool_call_arguments():
    # RG1 round 2: streamed tool-call argument deltas count toward the
    # content ceiling — endless gibberish in the arguments stops the
    # attempt (stream closed, no second model call) before wall time
    def arg_chunk():
        return _Chunk(_Delta(tool_calls=[types.SimpleNamespace(
            index=0, id="call_1",
            function=types.SimpleNamespace(name="lookup",
                                           arguments="x" * 500))]))

    stream = FakeStream([arg_chunk() for _ in range(6)]
                        + [_Chunk(finish="tool_calls")])
    client = FakeClient(stream)
    with pytest.raises(B.RunawayReply) as exc:
        B._run(client, "m", [{"role": "user", "content": "hi"}], 0.8, 4096,
               runaway={"runaway_guard": {"max_reply_chars": 1200}})
    assert exc.value.reason == RG.REASON_CONTENT
    assert stream.closed, "the stream must be closed on trip"
    assert stream.consumed < 6, f"consumed {stream.consumed} of 7 chunks"
    assert client.chat.completions.calls == 1   # no second model call
