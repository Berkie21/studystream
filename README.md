# StudyStream - working prototype

A live study-room platform: tutors go live, anyone watching can paste a question
with a **bounty** attached, and the tutor works through the queue on stream. Price
buys priority, and everyone in the room hears the answer.

Built as a school project prototype. Python standard library + one HTML file,
no installs, no accounts, **no real money anywhere in this code**.

---

## Run it

```bash
python3 server.py
```

Then open <http://localhost:8765>.

To see both sides, open that URL in **two browser windows** (or one normal + one
private window - they need separate sessions):

1. Window 1: enter a name -> **Go live as a tutor** -> fill in the session -> **Go live**
2. Window 1: **Start camera + mic** (grant permission) or **Share screen**
3. Window 2: enter a different name -> click the room in the lobby
4. Window 2: paste a question, set a bounty, **Ask**
5. Window 1: the question appears in the queue sorted by bounty -> **Answer**

**Simulate 3 students** spawns fake students who join, chat, and ask paid
questions, so you can demo a busy room by yourself during a presentation.

---

## What is real vs. faked

| Real | Faked |
|---|---|
| Live video/audio, browser to browser (WebRTC, peer-to-peer) | Credits - a demo wallet, no payment processor |
| Chat, presence, join/leave | Identity - type any name, no sign-up or verification |
| Question queue, priority by bounty + waiting time | Persistence - all state is in memory, restart wipes it |
| Escrow: your credits are held when you ask, released when answered, refunded if you withdraw or the session ends | Credential checks - the host ticks "verified" by eye, nothing is validated against a registrar |
| Tutor applications, credentials, star ratings, demand-based pricing | Age checks, disputes, refunds, payouts |
| Platform fee (20%) and live session economics | Scale - peer-to-peer video works for a handful of viewers, not 500 |

### Files

- `server.py` - HTTP API, in-memory rooms/users/questions, escrow and payout logic,
  and the relay for WebRTC signaling. ~330 lines.
- `app.html` - the whole client: lobby, room, video, chat, question market.
- `.claude/launch.json` - dev-server config, ignore it if you are not using Claude Code.

### How the video works

Browsers talk directly to each other over WebRTC. The server only passes the
connection offers back and forth; the video never touches it. The tutor holds one
connection per viewer ("mesh"), which is fine for a classroom demo and falls over
around 5-10 viewers. A real version needs an **SFU** (the tutor uploads once, the
server fans it out) plus a **TURN** relay for students behind strict school
firewalls. That is the main infrastructure cost of this idea.

---

## Applying to teach, and why credentials come before reviews

A new platform has no reviews. The first tutor to go live has taught nobody here,
so there is nothing for a student to go on, and five stars from nobody means
nothing. The application fills that gap until the ratings exist.

Three kinds of claim live in the app and they are never mixed together:

| Kind | Where it comes from | Badge |
|---|---|---|
| **claimed** | typed by the tutor on their application: degree, TA work, tutoring jobs, course grades, hours taught elsewhere | grey "N claimed" |
| **verified** | the host saw evidence - a transcript, a TA letter, a department email - and ticked the box | green "verified" |
| **measured** | counted by this server and untypeable: sessions, minutes taught, questions answered, star ratings from the students who paid | gold "4.8 ★ 12" |

**Apply to teach** in the lobby opens the form: school, program, year, subjects,
hours taught, credentials (one row each), an optional pasted resume, links, and a
short pitch. It goes to the host panel. The host can **approve as claimed**,
**approve + credentials verified**, or **decline** with a note back.

Approving sets `can_stream` and records which subjects the person was approved
for, which is also what the pricing engine counts as supply.

Two deliberate limits:

- **No file uploads.** A transcript is an identity document. Storing one needs
  durable, access-controlled storage with a deletion policy, and this server
  keeps everything in memory on a free host. Paste the text or link to it
  instead. Doing it properly is a real piece of work, not a checkbox.
- **Links are shown as plain text, never as clickable links.** Anyone can apply,
  and a clickable link on a public profile is a free phishing slot.

### Ratings

After a question is answered, the student who paid for it can rate the answer
1-5, once. The average shows on the tutor's room card, in the room header and on
their profile. Credentials are what the tutor says; this is what the people who
paid them thought.

---

## Your school, and course codes

The app has two layers, and the open one is not switched off by the other.

**The open layer** is what it always was: any subject, any approved tutor, anybody
watching. `Essay help`, `Organic chemistry`, whatever somebody types.

**The school layer** sits on top. A room can carry a course code, a tutor carries a
school, and a student types the courses they are taking. The lobby then filters
three ways - everything, my school, my courses - and when a room opens in a course
somebody is taking they get a notification that says so by name:

    Priya went live in CHEM*1040 - W24 final, worked through

Course codes are read loosely on purpose. `chem1040`, `CHEM 1040` and `chem*1040`
all normalise to `CHEM*1040`.

### Why the course code is also the price

Guelph writes course codes `SUBJ*1234`, and the first digit of the number is the
year level. That is a fact out of the calendar, so pricing a course stops being a
guess about what the words "organic chemistry" are worth:

| Course level | Tier | Base |
|---|---|---|
| `*1000` | first-year core | 12 cr |
| `*2000` | upper-year | 18 cr |
| `*3000`, `*4000` | specialised | 26 cr |
| `*5000` and up | graduate / rare | 38 cr |

A room with no course code still falls back to the keyword table, so the open layer
prices exactly as it did before.

### Two kinds of session

Rooms say which they are, because the TAs who described them were clear that these
are different jobs:

- **walkthrough** - planned. A past final or a problem set, usually with a blank
  follow-along document the room opens alongside the stream and fills in as the
  tutor does. Preparing three hours of material is work, which is why this is the
  session type a premium is defensible on.
- **question room** - a blank page. The queue decides what gets explained.

The follow-along document is a link, and only `http` or `https`. The *finished*
document is deliberately not the product: anybody can get worked answers out of a
model, and the thing being sold here is a person explaining it.

### What is not verified yet

School and courses are **self-declared** and labelled that way everywhere they
appear. Signing in with a `@uoguelph.ca` address would turn that into a real badge,
and would auto-verify a TA from a department address - but a verification that
disappears when the free instance sleeps is worse than none, so that waits for a
database. Schools live in one dictionary in `server.py`; adding Western is adding a
line.

Nothing here claims any affiliation with the University of Guelph, and nothing
should.

## Subscriptions, and an archive that dies every semester

There are two paid prices and a free tier, spaced on four axes rather than
one, because a single axis makes the middle tier look like a tax.

| | Free | Pro $7 | Pro Plus $14 |
| --- | --- | --- | --- |
| Ordinary rooms, live | watch | watch | watch |
| Replays | sees they exist | all of them | all of them |
| Credits a month | 0 | 50 | 110 |
| Off every question | - | 10% | 25% |
| Off unlocking notes | - | 25% | 50% |
| Exam-week door | $5 | $3 | **walks in** |

That last row is the shape of the ladder. Pro is the everyday tier. Pro Plus is
the one that pays for itself in the week anybody actually needs it: the step up
costs $7, and two events in a December week is $10 of door.

A credit is ten cents (`CREDIT_CENTS`), which is the only exchange rate in the
file. It exists so a $5 door and a 20-credit question can sit on the same
screen without lying about each other.

The discounts come out of the platform, never out of the tutor. A Pro Plus
reader pays half to unlock a session's notes; the tutor is still paid on the
full price. Same for a discounted question: the floor moves for the asker, the
split does not move for the tutor.

### The replay and the notes are sold differently

An archived session holds two things, and they are not the same purchase:

- **the replay** - watching it back is what the plan buys, and `can_watch()`
  is the gate;
- **the notes** - the written question-and-answer record. That costs credits,
  one session at a time, whether or not you subscribe. `h_unlock()` charges
  `unlock_price` (half of one question in that room, floor 5 credits) and pays
  the tutor 80% of it on the same split as a live bounty.

A replay is a recording of a room. The written answers are somebody's writing,
so the person who wrote them gets paid every time somebody opens them. That is
the whole reason for a tutor to write an answer down properly instead of
waving at the camera.

**Nothing is actually recorded yet.** There is no recorder in this prototype -
the video is peer-to-peer WebRTC and goes nowhere - so `video` is `False` on
every entry and the replay panel says so to your face. The permission is real,
the file is not.

## Events: the week that pays for the other eleven

Ordinary nights are free to watch. The week before a midterm is not.

An **event** is a session with a clock and a door. A tutor schedules one
(`h_schedule`), people buy a ticket beforehand (`h_ticket`), and the credits
sit in escrow exactly like a question bounty until the session has happened.
`h_go_live` turns the event into an ordinary live room with `room["event"]`
set; `door_check()` stands between that room and anybody without a ticket;
`settle_event()` pays the tutor the gate minus the usual 20% when the room
ends.

Nothing in this puts a tutor on a shift. An event is an offer, not a rota:

- they can call it off, and `refund_event()` returns every ticket with a
  notification saying why;
- if they simply never turn up, `event_sweep()` refunds everybody
  automatically `EVENT_GRACE` (45 minutes) after the advertised start;
- the same sweep fires the countdown notifications at an hour, twenty minutes
  and five minutes out, and clears events belonging to a term that has ended.

This is the only arrangement that pays enough to get a good tutor out of bed at
11pm. A hundred people at the door is $500 for two hours, and the hundredth
seat costs nothing to fill. Three questions at 20 credits is not a reason to
clear an evening.

A Pro Plus member walks in free, and the tutor is **still paid** for that
seat - `DOOR_TO_TUTOR` credits, out of subscription money, because the tutor
did not offer that discount.

### The clock runs in the browser

The countdown on each event card ticks once a second off the timestamp the
server already sent (`tickCountdowns`). The event list itself is refetched
every 15 seconds. Polling once a second just to redraw a countdown would be a
silly thing to do to a free instance.

### Checkout, and why the card box is dead

Picking a plan goes through a checkout screen: what you are buying, what it
costs, what lands in your wallet, and a card form. The card fields are
`disabled` - you cannot type into them, by design. A prototype on a free host
has no PCI compliance, no processor and nothing safe to do with a card number,
so a box that accepted one would be a trap rather than a feature. The screen
says that in the box itself rather than in a footnote.

The button underneath says **"Activate Pro without paying"**, which is exactly
what it does. Nothing is charged anywhere in this project.

The real version is **Stripe Checkout**: the card is typed on Stripe's own
page, the server only ever sees a token saying it worked, and tutors are paid
out through **Stripe Connect** - which is also what turns the 20% platform cut
from a number in a demo into something with a legal shape. `/app#pro` and
`/app#plus` deep-link straight to checkout, so the buttons on the home page
land where the Stripe redirect would.

**Neither a plan nor an unlock buys a better place in a live queue.** That
queue is paid for question by question by the people in the room, and letting
a subscriber jump it would be selling something those people already bought.

### The archive is wiped at the end of every term

`term_of()` puts today in one of three Guelph semesters - Winter (January to
April), Summer (May to August), Fall (September to December). Every archived
session is stamped with the term it ended in, and `sweep_archive()` deletes
everything stamped with any other one. It runs on the monitor's loop, so the
turnover happens by itself.

This is a product decision, not a disk limit:

- a course changes between terms, so last year's walkthrough of "the final" is
  a walkthrough of a *different* final, and a confident wrong answer is worse
  than no answer;
- it keeps the thing a reason to turn up live, instead of a library that
  slowly replaces the people who made it;
- an answer somebody paid for stops following them around forever.

What is kept is the question text and the answer. **Who asked is not** - no
name, no uid. A session where nothing was answered archives nothing.

An unlock dies with the term too: somebody who pays 10 credits for a session's
notes in December loses them in January, same as the subscriber. The archive
page prints the exact wipe date above every card so nobody is surprised.

The obvious cost: a student who pays in December and comes back in January
finds an empty shelf. That is the deal, and the term bar at the top of the
archive says the exact date it empties, every time you look at it.

## What a question costs

Not one flat number. The minimum bounty in a room is built from four pieces, and
every one of them is shown to the person paying - a price that moves without an
explanation feels like being cheated.

| Tier | Base | Looks like |
|---|---|---|
| intro | 8 cr | algebra, essay help, study skills |
| first-year core | 12 cr | calculus, intro chem, Python, stats |
| upper-year | 18 cr | organic chem, linear algebra, data structures |
| specialised | 26 cr | biochem, thermodynamics, machine learning |
| graduate / rare | 38 cr | quantum, actuarial exams, thesis work |

Subjects are matched by keyword, longest match first, so "organic chemistry"
beats "chemistry". Anything unrecognised lands on tier 2.

On top of the base:

| Multiplier | Range | When |
|---|---|---|
| scarcity | up to **x1.45** | few approved tutors for the subject; a tutor who is live counts double |
| demand | up to **x1.20** | open questions per live room in that subject |
| exam | **x1.15** | inside an exam window (December, April, and the short summer ones - edit `EXAM_WINDOWS`) |

Capped at **double the base**, whatever happens. The room's floor and fee are
frozen when the room is created, so they cannot move under someone already in it.
A tutor may charge above the floor; they cannot go below it, which is what stops
a race to the bottom.

### The premium goes to the tutor, not the platform

The platform's fee is **20% of the base price**, never 20% of the premium. So the
effective fee rate shrinks as the multiplier grows: at x1.45 it is 14%, at the
x2.0 cap it is 10%. A scarce subject in exam week pays the tutor substantially
more and earns the platform the same as a quiet Tuesday.

That is deliberate. Scarcity pricing is supposed to pull tutors toward the
subjects nobody is covering. It cannot do that if the house takes the difference.

Everything above is in one block at the top of `server.py` - `TIER_BASE`,
`SUBJECT_TIERS`, `EXAM_WINDOWS`, `EXAM_BUMP`, `SCARCITY_*`, `DEMAND_*`,
`PRICE_CAP`. Change a number and every screen follows.

---

### Where the form lives

The application form is on the **home page**, at `/#apply`, not inside the app.
Somebody should be able to apply without working out what the app is first.
Submitting it creates their account and sends the application in one call, and
the uid is kept in `localStorage`, so:

- coming back to `/#apply` in the same browser reloads their application to edit
- opening `/app` in the same browser signs them straight back in as that person

The panel inside the app is now only a status card and a link back to the form.

---

## The survey

At `/#survey` on the home page. Five questions, written to test what somebody
would *do* rather than whether they like the idea: what they did last time they
were stuck, what they would pay at 11pm before a midterm, whether they would go
live and teach for about $20/hour, and what would stop them. Email is optional.

The host panel shows a running count, how many said they would pay anything,
how many would teach, and the most recent answers in full.

**Pull the CSV before the server restarts** - like everything else here, the
answers are in memory and a restart or a sleep wipes them:

```
/api/survey.csv?uid=<your host uid>
```

Host only; anyone else gets a 403. The download link is in the host panel.

---

## Who can stream, and what gets filtered

### Permission to go live

Anyone can watch, chat and ask questions. **Nobody can stream until the host says
so.** There are two ways in:

- **Tutor codes.** Set `TUTOR_CODES` where the server runs to a comma-separated
  list, e.g. `calc-tutor-1,chem-tutor-2`. Give one code to each person you have
  vetted; they enter it once and can go live. Codes live in the environment, so
  they survive restarts.
- **Live approval.** Anyone can press "Request permission" with a short note. The
  host sees it in the host panel and clicks Approve or Deny. Approvals granted
  this way are lost on restart, because nothing is stored on disk.

The host unlocks their panel with the key in `OWNER_KEY`. If you do not set one,
the server generates a random key and prints it in the log at startup. The panel
lists who is waiting, who is live, and a **Revoke & end stream** button that both
takes permission away and cuts that person's stream immediately.

Set both where the server runs. On Render: your service -> Settings ->
Environment -> Add environment variable.

| Variable | Example | What it does |
|---|---|---|
| `OWNER_KEY` | a long random string | Unlocks the host panel |
| `TUTOR_CODES` | `calc-1,chem-2` | Invite codes that let someone go live |

### The room monitor

A watcher thread sweeps every live room every 20 seconds and speaks up in the room
when something looks wrong:

- **a queue nobody is working** - questions open more than 8 minutes, credits sitting
  in escrow
- **a tutor who has gone quiet** - no chat and no answers for 10 minutes while people
  are watching
- **repeat abuse** - three blocked messages auto-mutes that person for 5 minutes, and
  the monitor says so in the room

Everything it notices also lands in the host panel as an alert feed.

**It is rules, not a language model.** It counts, times and compares. It cannot read
tone, sarcasm or context, and a clever insult goes straight past it. Making it
genuinely intelligent means calling a model from `review_room()` in `server.py`,
which needs an API key and costs money per call - that is the honest upgrade path,
and it is why this version does not do it.

### Notifications

Every user carries a list of things that happened to them. The bell in the header
shows an unread count; the panel lists them.

| Who | Gets told when |
|---|---|
| **Host** | someone applies to teach, someone asks to go live, the monitor raises an alert, a message is pulled, someone is muted |
| **Tutor** | a question is asked in their room (with the bounty), a student rates one of their answers, someone may be in distress |
| **Student** | their question is answered, their application is approved or declined, they are approved or revoked, they are muted, a message of theirs is removed |

Clicking **Desktop alerts** asks the browser for permission; after that, anything
new raises a system notification *while the tab is in the background*.

**This is in-app only.** No email, no SMS, no phone push. Those need a mail
service or a push provider, an account and a bill. If StudyStream is closed, it
cannot reach you - say that plainly rather than letting people assume otherwise.

### The model reviewer

The word list is the first pass: instant, free, and only catches what it was told
about. The second pass is a real language model.

Every message that gets past the rules is sent to the model, which answers with
one word. **ABUSE** pulls the message back out of the room, tells the sender, and
counts as a strike. **DISTRESS** quietly tells the tutor. **OK** does nothing.

It runs *after* the message posts, in a background thread, so chat stays instant
and a slow or failed API call can never stop someone talking. The visible
trade-off: a nasty message can sit on screen for a second or two before it
disappears. A failed call answers OK - a moderator that breaks must not become a
moderator that silences everyone.

To turn it on, set these where the server runs:

**The key is checked once at startup.** A call that fails answers "ok", because
a moderator that breaks must not become a moderator that silences everyone - but
a server that fails open while the panel says **On** is worse than one that says
**Off**, since the host believes every message is being reviewed when not one is.
So:

- at boot, one cheap call goes out in a background thread
- if the API answers 401 or 403, the reviewer turns itself **off** and the host
  panel says, in red, *"the API rejected the key (HTTP 401). Nothing is being
  reviewed by the model."*
- if a working key is revoked mid-session, three consecutive rejections turn it
  off the same way
- any other failure - a timeout, the API being down - leaves it on and only
  raises the error count, because that is temporary and a wrong key is not

A failed call is never read as a verdict, so an outage cannot get an innocent
message pulled or flag somebody as being in distress.

| Variable | Default | What it does |
|---|---|---|
| `ANTHROPIC_API_KEY` | *(none)* | Your key from console.anthropic.com. No key = rules only |
| `MODERATION_MODEL` | `claude-haiku-5-5` | The model to ask |
| `MODERATION_MAX_PER_MIN` | `60` | Hard cap on calls per minute, so a flood cannot run up a bill |
| `MODERATION_URL` | Anthropic's API | Point at a proxy, or a stub while testing |

The host panel shows whether it is on, and how many messages it has checked,
pulled, flagged and failed on.

**It costs money per message.** A fraction of a cent with the small model, but not
zero, and a busy room is a lot of messages. The per-minute cap is the only thing
between you and a surprise bill.

### The content filter

Every name, room title, chat message and question passes through `moderate()` in
`server.py`. It works at three levels, because swearing and cruelty are not the
same problem:

| Level | What it catches | What happens |
|---|---|---|
| **mask** | ordinary swearing | Message posts, the word is starred out: `f****** confusing` |
| **block** | aimed at a person: "kys", "you're an idiot", threats | Message never posts; sender is told why. A blocked question costs no credits |
| **flag** | someone who sounds like they are struggling: "I want to kill myself" | Message posts, the sender gets a kind note, and **only the tutor** is told privately |

Blocking is deliberately about *targets*, not topics: "this question is stupid"
posts fine, "you are stupid" does not. Flagged messages are not treated as abuse
and are not deleted, because silencing someone in distress helps nobody.

**Be honest about this in your presentation:** a word list is the weakest kind of
filter. It handles casual nastiness and typo-dodges like `sh1t` and `fuuuck`, and
anyone determined to get around it will. There is a `SLUR_WORDS` list in
`server.py` left deliberately empty - drop in a maintained list (the "LDNOOBW"
list on GitHub is the usual one) before this goes near real students. Real
platforms run a filter like this *plus* human moderators *plus* a report button.
What you have is the first of those three.

---

## The site

`/` is the public landing page (`site.html`), `/app` is the application itself
(`app.html`). Colours are red, gold and white in the `:root` block of each file -
swap those two hexes for the official University of Guelph values and every screen
follows. The logo is inline SVG in both files, so there is no image to host.

## Putting it online

The prototype runs on your machine at `localhost`, which only you can reach. To
give it a public URL that anyone can open, deploy it to **Render's free tier**.
The repo already contains everything the host needs: `render.yaml` (the service
definition), `requirements.txt` (there are no dependencies - the file just tells
Render this is a Python project), and a server that binds `0.0.0.0` and reads
the `$PORT` the host assigns.

**1. Put the code on GitHub** (no command line needed)

- Sign in at <https://github.com> and click **New repository**
- Name it `studystream`, leave it Public, click **Create repository**
- On the empty repo page click **uploading an existing file**
- Drag in `server.py`, `app.html`, `render.yaml`, `requirements.txt` and `README.md`
- Click **Commit changes**

**2. Deploy it on Render**

- Sign in at <https://render.com> (signing in with GitHub is easiest)
- **New** → **Web Service** → pick your `studystream` repo
- Render reads `render.yaml`, so the settings should already be filled in:
  runtime Python, build `pip install -r requirements.txt`, start `python3 server.py`
- Choose the **Free** instance type → **Create Web Service**

First build takes a few minutes. You then get a URL like
`https://studystream.onrender.com` that works from any browser, anywhere, with
no account needed by the people you send it to.

### What to expect once it is public

- **The free tier sleeps.** After about 15 minutes with no visitors the service
  shuts down, and the next visit takes ~30 seconds to wake it. Open the link a
  minute before you present.
- **Sleeping wipes everything.** All state is in memory, so rooms, questions and
  credits reset. Fine for a demo; the fix is a real database.
- **Chat and the question queue work globally.** That whole side is just HTTP.
- **Video between different networks will often fail.** WebRTC needs a relay
  server (TURN) to get through home and campus firewalls, and there isn't one
  here. On one network, or between two people whose routers cooperate, it
  connects; across the internet it frequently will not. Adding TURN (and an SFU
  for rooms past ~8 people) is the real infrastructure cost of this product -
  the same point the economics slide makes.
- **There is no authentication.** Anyone with the link can go live under any
  name. That is deliberate for a prototype and unacceptable for anything real.

---

## Is it viable?

### The design decision that matters most

Your own SWOT listed "people might not always have questions" as the weakness.
Flip it: **the spectator is the business.** Somebody watching a good tutor work
through someone else's problem is getting value without asking anything, and
costs you almost nothing to serve. That is what makes the unit economics work -
one answer, many learners - and it is why this should be priced as a room, not
as a 1-to-1 call. The prototype leans into this: the queue is public, answered
questions stay visible, and the stats panel shows the tutor's rate per hour
rising with room size.

### Rough economics

One tutor, answering ~12 questions an hour at ~$2 a question:

| | |
|---|---|
| Gross per tutor-hour | $24 |
| Platform cut at 20% | $4.80 |
| Tutor keeps | $19.20 |
| Video cost, 50 viewers, 1 Mbps, cheap egress (~$0.01/GB) | ~$2.25/hr |
| Payment processing (~3% + fees on small amounts) | ~$1.20/hr |
| **Platform margin** | **~$1.35/hr** - thin, and worse with more viewers than askers |

That is survivable but tight, which tells you the price per question has to be
higher than you'd guess (or there's a subscription for watchers), and that cheap
bandwidth is not optional. Small transactions get eaten by card fees - credit
packs bought in bulk, like the prototype's wallet, are the standard fix.

### The real threats (not the ones in your SWOT)

1. **AI, not tutor availability.** Your stated advantage is "your tutor isn't
   always free." But the student's actual alternative at 11pm is a chatbot that
   answers instantly, in any subject, for $0-20/month. Chegg lost roughly 99% of
   its market value between 2021 and 2025 largely to this. Anything that is just
   "paste homework question, get answer" is competing with free. **What AI does
   not give you is a person who notices you're lost, and other students in the
   room.** Lean there.
2. **Academic integrity.** A paid, anonymous, instant-answer service is exactly
   what schools classify as contract cheating. App stores and payment processors
   are wary of the category. You need a visible "we explain, we don't do your
   graded work" rule, and it has to be enforced on stream.
3. **Minors + live video + money.** This is the hardest one. Under-18 users,
   unmoderated live streams, strangers, and payouts is a combination that brings
   COPPA, child-safety obligations, KYC checks on tutors, and real liability. It
   is also a solvable problem - verified tutors, no viewer camera, recorded and
   reviewable sessions - but it has to be designed in, not patched on.
4. **Cold start.** A marketplace is empty until both sides show up, and nobody
   wants to be the only student in an empty room at 2am. Worldwide coverage is
   the end state, not the starting plan.

### What makes it work (the realistic version)

Narrow it until liquidity is possible: **one exam, one term.** AP Calc BC in the
six weeks before the exam, or your school's chem final. A handful of good tutors
on a published schedule, not open 24/7. Cram sessions where 40 people show up
because the exam is Thursday, questions queued by bounty, and a subscription for
the people who just want to watch. If a room reliably has 20 students in it, you
have a business; if it has 2, you have an expensive video call.

### Verdict

- **As a school project: yes, clearly.** The mechanic works, it demos well, it
  has a defensible argument behind it, and you have running code.
- **As a business: viable only in the narrowed form.** Pay-per-question
  homework answering, worldwide, is a fight against free AI. "Live exam-prep
  rooms where the queue is priced" is a real product with a real reason to be
  synchronous.

### If you keep building

1. Accounts and a database (the prototype forgets everything on restart)
2. Ratings and tutor verification - trust is the whole product
3. An SFU for video, so a room can hold more than ~8 people
4. Stripe Connect for real payouts, and a refund/dispute path
5. Moderation tools and an integrity policy you can actually enforce
