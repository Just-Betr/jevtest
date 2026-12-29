# Security

Please report security problems privately through GitHub's
[private vulnerability reporting](https://github.com/Just-Betr/jevtest/security/advisories/new), not in a public
issue.

## What jevtest sends where

- **To TypeSafe (Jev), at `api.typesafe.ai`:** the screen as text (element kinds, labels, positions) and the questions about it. Text
  the app shows on screen is part of that; password fields show only dots.
- **`${NAME}` values** from `.env` or the environment are put into the app only when a step needs them. Logs,
  reports and everything sent to Jev keep the `${NAME}`, including where the app shows the value on screen.
- **The lockfile** stores Jev's answers, a hash of each screen they were asked about, and the names of the elements the
  saved `do:` steps use. The JSON report and the screenshots in the results folder do show whole screens: treat that
  folder as you would the app.
- Nothing else leaves the machine.

## What a run leaves on your computer

Results hold screenshots and full screen text. On iOS, Xcode records typed text: jevtest leaves it out of its log
and removes Xcode's result bundle when the run ends; a run that is killed leaves that bundle in your temporary folder.

## How jevtest protects a run

- The API key is sent only to `api.typesafe.ai`: a redirect to another host is refused.
- The on-device agents answer only requests with the run's own random token, on both platforms.
- The cache folder is made readable by you alone.
