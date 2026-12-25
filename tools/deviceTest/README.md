# Release check on a real phone

`deviceTest.py` checks a new build on a real phone over USB (adb): what an emulator can't show, plus
the instrumented tests (`app/src/androidTest`) run on that phone. It needs only Python 3 and adb on
the computer the phone is plugged into; no Android SDK, nothing to build there.

**Your WorkTime is not touched.** The bundle's APKs are a test build with their own package name
(`com.kevinrempel.worktime.devicetest`): a second "WorkTime" next to yours, with its own data. The
script installs, resets and in the end removes only that one, so the check can run on your everyday
phone. While it runs there are two WorkTime icons, and an NFC tag asks which app should take it.

| Stage | What it checks |
|---|---|
| info | phone, Android / e/OS version, screen, mail apps |
| upgrade | previous release with test data → new build installed over it: every table, column and row kept, database at the newest version, no crash |
| screens | every tab and every Settings page opens; a screenshot of each, in English and German (German needs Android 13+) |
| sync | the real folder picker; a simulated desktop adds, deletes and changes a record (a conflict): all arrive, the newer change wins, the conflict is shown |
| scenarios | the steps in `testData.json`, e.g. the sick-leave mail opening in the real mail app |
| secrets | birth date and insurance number in no file of the app or the sync folder |
| tests | the instrumented tests, on this phone |

## 1. Get the bundle

The bundle has the three APKs (previous release, new build, tests), this script, its test data and the
app's texts.

- From GitHub: Actions › **Device test bundle** › Run workflow (give the previous release tag, or
  leave it empty for the newest), then download `worktime-device-test` from the finished run.
  Pushes that change `tools/deviceTest/` build it too.
- Or build it where the Android SDK is: `tools/deviceTest/makeBundle.sh v3.3` →
  `build/deviceTest/worktime-device-test.tar.gz`.

Unpack it into an empty folder on the computer with the phone:

```
mkdir -p ~/worktime-device-test && cd ~/worktime-device-test && unzip ~/Downloads/worktime-device-test.zip
```

(or `tar -xzf worktime-device-test.tar.gz` for the one from `makeBundle.sh`).

## 2. Phone and computer (once)

1. Computer: `sudo apt install adb python3`.
2. Phone: Settings › About phone › tap **Build number** 7 times; Settings › System › Developer options ›
   **USB debugging** on.
3. Phone: screen lock **None** (or Swipe) for the test, so the script can wake the screen.
4. Connect USB, accept **Allow USB debugging** ("Always allow"). `adb devices` must list it as `device`.

## 3. Run

```
cd ~/worktime-device-test && python3 deviceTest.py
```

It runs about 20–30 minutes. Don't touch the phone meanwhile. If the folder picker can't be driven
automatically, it asks you to pick `0-WorkTimeTest` (top level of the phone storage) by hand and
press Enter. At the end it removes the test app and `0-WorkTimeTest`. If the mail app stays open,
delete the draft there.

Only some stages: `python3 deviceTest.py --only upgrade,sync` (stages without `upgrade` install the
new build with the test data themselves).

Results: `results/<time>/summary.md`, screenshots and UI trees in `screens/`, the databases in `db/`,
the log in `logcat.txt`, everything packed in `results/<time>.tar.gz`.

## Changing what it checks

The script knows no feature. Everything specific is in `testData.json`:

- `seed`: rows per database table, written into the previous version's database. Columns or tables
  that version doesn't have are left out (and reported). Values relative to the day of the test:
  `@date(-3)`, `@workday(-1)`, `@ms(workday(-1) 08:00)`, `@first(places.id)`.
- `sync`: which list and record the simulated desktop deletes and changes, and the record it adds.
- `scenarios`: steps through the app by string key from `strings.xml` (`page`, `tab`, `tap`,
  `tapIfShown`, `type`, `expectText`, `mailApp`, `shot`, `back`, `wait`; `{"text": "OK"}` for a
  literal text). The script stops at once if a key doesn't exist in English and German.
- `secrets`: values that must be in no file.

A new feature's checks belong in `app/src/androidTest` first: the `tests` stage runs them on the phone
too, without any change here.
