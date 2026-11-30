# ADR 0009 — Every run goes through the queue; one job per episode; the Progress tab follows the live job

Date: 2026-11-30 · Status: accepted (owner: "I can start a run in the Episode view, it should automatically take its
spot in the queue (run if it's the first entry, be queued up if there is a currently running episode stage), and if
I construct several steps in the queue, the status of those steps should be reflected in each episode's individual
views." — "Yes, proceed with A-F.")

## Context
Flex, 2026-11-30. The queue's delivery job of S02E05 had 13 of 15 steps done and was waiting for QC. At 08:09 a
second delivery job of the same episode was started from the episode view, which ran plans in the window, apart
from the queue. It stack-rendered for 5 h 54 min beside the queue job. When the app closed at 10:10 it had just
started its film-cadence step, which changed the cadence log the queue job's finished cadence step had made. On
restart the queue job checked its finished steps, found cadence changed and started again from cadence. The
Progress tab meanwhile showed the newer, dead job (it showed the newest job), the episode list showed the queue
item's pre-restart 97 %, and "Already running" named the window's own process. S02E07's stack render, cancelled at
the same close, had written straight to the master's name; every later run failed on the 7,685-frame file.

## Decision
1. **One way to run (A).** `MainWindow.start_plan` puts the plan in the queue (`QueueStore.add_plan`, kind from
   the job id: intake / delivery / reencode, else `run` for work a review window planned). It starts at once when
   the queue has room, otherwise when its turn comes. Run intake / Run to delivery do the same
   (`_run_episode_work`). An episode already in the queue is not added again: the message names its place and step
   (`Services.describe_queue_item`, F).
2. **One job per episode (B).** `Engine.run` holds `<episode state>/.episode-run.lock` (stale owners taken over)
   around the job lock; a second job of the same episode stops before touching any file, whatever started it.
3. **The Progress tab is authoritative (C).** `Services.current_job`: the job the queue runs; else one a live
   process here runs; else the job a waiting queue item will carry on; else the newest. The Progress tab, the run
   picker (which marks the queue's job) and the episode list use it. A running queue item's own tracker is shown
   from its first moment; a waiting item shows its plan's steps. Pause and Cancel on the tab drive the queue's run.
   The end-of-run banner (waiting for you / stopped / finished with the file) comes from the queue's end.
4. **Picking up after a restart (D).** At start-up `Services.sweep_stale_locks` removes this machine's job, episode,
   manifest and queue-runner locks whose process is gone (logged); other computers' locks are left alone. Queue
   items that were running go back to queued and carry on their own job (already so); a step left "running" is the
   only one redone (already so).
5. **Stack render (E).** Orc renders into `…-stack-master.partial.mkv`, renamed only once its frames are proven; a
   master whose frame count is not the episode's is moved aside as `….previous-attempt.mkv` and rendered again.

## Consequences
* The window no longer runs plans itself. Its own runner (`PlanWorker`, `self.thread`) is unused by the app and is
  left in place for now; removing it is a clean-up for later.
* Pressing Run starts the queue if it was stopped, so items already waiting in it start too, in their order.
* Pause is process-wide (it pauses every tool the app runs), as before.
* The catalog check's thread no longer belongs to the window (`_BACKGROUND`): a window closed while the Archive
  answers no longer destroys a running thread. This was the intermittent "Qt abort" in the test suite.
