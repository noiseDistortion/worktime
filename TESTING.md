# Testing

What is tested automatically on every push and pull request, how to run it yourself, and what still
has to be tried by hand on a real phone before a release.

## Automatic (GitHub Actions, `.github/workflows/tests.yml`)

| Job | What it checks |
|---|---|
| Unit tests (app + desktop) | `app/src/test`: times, overtime, vacation maths, backup, sync merge. `desktop/src/test`: the desktop database and sync through a folder, the texts in English and German, and the **desktop UI tests** (below). The desktop tests run twice, in UTC and in Berlin time. |
| Instrumented tests (API 26, API 35) | `app/src/androidTest` on an Android emulator: the oldest Android the app supports and a current one (below). |

**Phone (`app/src/androidTest`)**

- `MigrationTest`: every database version the app was released with (`app/schemas/`) is upgraded to
  the current one on real Android SQLite, the data checked, then opened with Room.
- `VacationScreensTest`: carry-over, vacation days per hours change and a company day, set through
  the screens; the Year tab must show the numbers.
- `SickLeaveTest`: sick-leave details typed in; birth date and insurance number only in the
  encrypted store (never in settings, backup or any file); the mail handed to the mail app with
  everything in it (the mail app is replaced); "Back at work today".
- `SyncOnDeviceTest`: a change from "the desktop" arrives through the sync folder, a conflict is
  noted (newer wins) and can be taken back.

**Desktop (`desktop/src/test/.../desktop/ui`)**, headless, with a throwaway data folder, a keyring in
memory and a mail program that only records:

- `PanesTest`: every view in the sidebar opens and shows something (a new view is covered by itself).
- `VacationPaneTest`, `SickPaneTest`: the same as the phone's tests, on the desktop screens.
- `DayPanelTest`: an entry and a "What I did" point added in the day panel are stored.

Both use the same test data (relative to today): 30 vacation days a year, 25 taken last year,
10 this year, ten work days before today.

### Run them yourself

```
./gradlew :app:testDebugUnitTest :desktop:test      # unit + desktop UI tests, no device needed
./gradlew :app:connectedDebugAndroidTest            # instrumented tests: phone or emulator attached (adb devices)
```

The instrumented tests replace the WorkTime data on the device they run on. Use an emulator or a
spare phone. Reports: `app/build/reports/androidTests/connected/`, `desktop/build/reports/tests/`.

### Setting it up in your repository

Nothing to set up: the workflow comes with the code, and GitHub's Linux runners have what the
emulator needs. Two things to know:

- Pull requests from forks: GitHub asks once per new contributor to approve the run
  ("Approve and run" on the pull request), see Settings › Actions › General.
- A failed run has the test reports attached (Summary › Artifacts); a failing UI test lists every
  text that was on screen.

When you add a database version: export its schema (build once, commit the new
`app/schemas/.../N.json`) and add a step to `MigrationTest`.

## Release check on a real phone (`tools/deviceTest`)

Before a release, on a phone over USB: `deviceTest.py` installs the previous release with test
data, updates it to the new build and checks every table and row survived, opens every tab and
Settings page (screenshots in English and German), syncs through the real folder picker with a
simulated desktop (new, deleted and conflicting record), opens the sick-leave mail in the real mail
app, checks the secrets are in no file, and runs the instrumented tests on the phone. The APKs are a
test build under their own package name (`…worktime.devicetest`), a separate app next to the real
WorkTime: the phone's own WorkTime data is never touched, and the test app is removed at the end.

The APKs come as one bundle: Actions › **Device test bundle** › Run workflow, or
`tools/deviceTest/makeBundle.sh` where the Android SDK is. The computer with the phone needs only
Python 3 and adb. Details: `tools/deviceTest/README.md`. What it checks is set in
`tools/deviceTest/testData.json`; a new feature's checks go into `app/src/androidTest`, which the
release check runs on the phone too.

## By hand on a real phone

Things neither an emulator nor the release check can show. Use a spare phone or back up first
(Settings › Backup).

| What | How | When |
|---|---|---|
| Real sync with the desktop | Phone and desktop on the same Nextcloud or Seafile folder: change something on each side, check it arrives on the other, make one conflict. | Once after a change to sync or backup |
| NFC tags | Sign in and out with a tag. | After a change to tags or sign-in |
| Widget and notifications | Home-screen widget and the status notification update while signed in and on a break. | After a change to them |
| German | Look through the `de-*` screenshots of the release check (`screens/`). | New texts |
| Signing key | The release APK installs as an update over the previous release (same key, or a rotation with lineage). | When the signing key changes |
