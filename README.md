# fa-funnel: measure your ADS-B receiver end to end, from what it decodes to what reaches FlightAware

fa-funnel shows whether a change to your receiver makes a difference at FlightAware, not just on your local graphs. It counts the same traffic twice, hour by hour: what your decoder (readsb or dump1090-fa) decodes, and what PiAware sends to FlightAware, on 1090 MHz and, with dump978-fa, 978 MHz UAT. Around that funnel it adds:

- side-by-side comparison with your other receivers, picked from a menu
- the running decoder and its settings, with every change marked on the charts
- MLAT sync and, on an Airspy with the [custom firmware](https://github.com/cnuwer/airspy-r2-firmware-patches), device health and RF noise
- your own notes and a CSV history in FlightAware's UTC days

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/tour-now-dark.png">
  <img src="images/tour-now.png" alt="The top of an fa-funnel page: decoder and FlightAware status chips, the Compare with menu, and live message, position and report rates">
</picture>

This guide describes fa-funnel 1.0.40 (December 17, 2026). The version you run is shown on its page; see Updating from an earlier version.

fa-funnel is an independent tool for people who feed FlightAware with PiAware. It is not affiliated with or endorsed by FlightAware.

## Quick start

On a receiver running PiAware and a decoder with a Beast output on port 30005, readsb or FlightAware's dump1090-fa, run these commands. fa-funnel needs Python 3.8 or later and nothing else.

```
git clone https://github.com/cnuwer/fa-funnel.git
cd fa-funnel
sudo install -m 755 fa-funnel.py /usr/local/bin/fa-funnel
sudo install -m 644 fa-funnel.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fa-funnel
```

Without git, install it with `sudo apt install git`, or download `fa-funnel.py` and `fa-funnel.service` from the [latest release](https://github.com/cnuwer/fa-funnel/releases/latest) and run the four `sudo` lines in the folder that holds them.

Then open `http://<receiver>:8091/` in a browser. Options, the two-receiver comparison, updating and removal are covered under Install, check and remove and Comparing two receivers below.

## A tour of the page

Each view below is from a live receiver, with the site names replaced. The images follow your light or dark setting, and so does the page itself. From 1.0.39 a switch at the page's top right picks the other one for your browser, since some trend lines read better in one or the other; switching back to match your device makes the page follow the device again.

**Today so far.** What your decoder heard next to what reached FlightAware, and how each figure compares with yesterday at the same hour.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/tour-funnel-dark.png">
  <img src="images/tour-funnel.png" alt="Today so far: what the decoder heard next to what reached FlightAware, with tiles comparing each figure with yesterday at the same hour">
</picture>

**The hourly charts.** Both sides of the funnel hour by hour, with your notes and the service's events marked where they happened.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/tour-charts-dark.png">
  <img src="images/tour-charts.png" alt="The six hourly charts: aircraft, Mode S only and no-position aircraft, position messages, reports, track minutes and aircraft reaching FlightAware">
</picture>

**Daily rhythm.** A week at a glance, one cell per hour, to see whether a change holds at every hour or only some.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/tour-heatmap-dark.png">
  <img src="images/tour-heatmap.png" alt="A heatmap of the last seven UTC days, one row per day and one cell per hour">
</picture>

**Two receivers side by side.** Pick the other site from the Compare with menu; the charts show both and the gap between them.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/tour-compare-dark.png">
  <img src="images/tour-compare.png" alt="Hourly charts comparing two receivers on one antenna, one line per site">
</picture>

**MLAT sync.** How many nearby receivers yours is synchronized with, hour by hour and against traffic.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/tour-mlat-dark.png">
  <img src="images/tour-mlat.png" alt="MLAT charts: nearby receivers in sync per hour, and sync against traffic">
</picture>

**Airspy health.** With the [custom firmware](https://github.com/cnuwer/airspy-r2-firmware-patches), counts read from the Airspy itself: lost and late sample blocks, tuner overload, hardware errors, stream restarts and the RF level at its ADC.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/tour-health-dark.png">
  <img src="images/tour-health.png" alt="The Airspy health table: lost, late and overloaded sample blocks, hardware errors, stall restarts and RF levels, read from the Airspy itself">
</picture>

**Signal and noise in dB.** How far aircraft rise above the noise, and how far the noise sits above the Airspy's own, hour by hour.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/tour-rf-dark.png">
  <img src="images/tour-rf.png" alt="Signal and noise in dB per hour, measured by the Airspy">
</picture>

**978 MHz UAT.** The same funnel for dump978-fa, one switch away at the top of the page.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/tour-978-dark.png">
  <img src="images/tour-978.png" alt="The 978 MHz UAT view: live rates and today's funnel for dump978-fa and faup978">
</picture>

## Summary for new users

fa-funnel shows, hour by hour, how much of what your receiver decodes actually reaches FlightAware. It counts the same traffic at two points: what your decoder (readsb or dump1090-fa) decodes, and what PiAware sends to FlightAware. The gap between the two is where local "improvements" often disappear. If the receiver also runs dump978-fa for 978 MHz UAT, a switch at the top of the page makes the same comparison for that band: what dump978-fa decodes against what PiAware's faup978 sends.

![The top of the fa-funnel page: what readsb decoded next to what PiAware sent to FlightAware for one UTC day](images/today-funnel.png)

*One receiver's day, read from the top of the page: 97% of the aircraft-minutes readsb tracked reached FlightAware, and 87% of the aircraft it heard were reported. The tiles compare each figure with yesterday up to the same hour.*

The two numbers differ because PiAware does not forward every message. It sends periodic summary reports for each aircraft, as rarely as [one every 30 seconds for a plane cruising level](https://discussions.flightaware.com/t/corrupted-number-of-reported-positions-by-skyaware/78245). Extra messages from aircraft you already track change little at FlightAware. New aircraft, longer tracks at the edge of range and better MLAT coverage are what move FlightAware's numbers.

**An important caveat:** fa-funnel measures what PiAware sends, not what FlightAware credits. FlightAware runs its own filtering and categorizing on its servers, and only part of that logic is published. Treat the FlightAware-side numbers, on either band, as the most FlightAware can count from your reports; its stats page may count fewer, and fa-funnel cannot see why.

To read the page in two minutes:

1. Check the status chips at the top of the page: readsb connected, faup1090 copy running, and on an Airspy receiver "Airspy lost buffers: 0". That last one comes from airspy\_adsb's own stats file, updated about once a minute; any number above 0 means the USB link or the CPU fell behind the Airspy and samples were dropped, and the chip says so if the file stops updating. From 1.0.15 a Decoder chip names the program feeding readsb, airspy\_adsb or stream1090, and the comparison site's chip names its decoder too. From 1.0.34 a line under the chips lists the decoder's settings, for this site and the comparison site: for airspy\_adsb the gain, sample rate, packing, preamble filter, CPU target, whitelist, FEC bits, DX mode, bias tee and timeout, and for stream1090 its input and output rates, the IQ FIR filter (`-q`) and, from the device file named by `-d`, the gain and bias tee. fa-funnel reads them from the running process's command line, so they are the settings in effect, wherever they were set (`/etc/default/airspy_adsb`, a service file or by hand). Listen and push addresses, file names and serial numbers stay off the page. From 1.0.40 they sit in a **Decoder settings** section under the chips, collapsed to one line that names each site's decoder; click it to open, and the page remembers whether it is open. Opened, it shows a card per site, its header tinted violet for this site and orange for the comparison site, as in the charts, with the decoder and how long it has been running (from the process's start time, so a restart of the decoder starts it again; a comparison site on an older fa-funnel shows no uptime). Each setting has a plain label, such as Error correction (FEC) or DX mode: On. A value that differs from the other site's is underlined, and when both sites run the same decoder, so is a setting only one of them has. The lost-buffers chip shows only while airspy\_adsb is running, so a receiver switched to stream1090 has none; see Switching a receiver between airspy\_adsb and stream1090.
2. Look at **Track minutes passed**, the first tile. It should stay close to 100% and steady from hour to hour; a dip means stretches of track that never reached FlightAware. **Aircraft passed** can fall when the decoder adds noise even though FlightAware gets exactly the same data, so read it alongside track minutes.
3. Compare the daily table with FlightAware's own stats page for the same UTC day.
4. After you change something (decoder, gain, filter, LNA), mark it with `sudo fa-funnel --note "what changed"` and compare the hours before and after. The FlightAware-side columns and charts are the ones that matter to FlightAware.
5. On a receiver with 978 MHz UAT, switch to the 978 view at the top. The ground-station table under the live cards is the quickest check that the 978 chain is healthy, whatever the traffic.

## When it helps

fa-funnel is most useful whenever you change something and want to know whether FlightAware will see the difference, not just your local graphs.

| Use case | What to watch |
| --- | --- |
| Comparing decoders (airspy\_adsb, stream1090, dump1090-fa, readsb's own) | Whether extra decoded messages become extra aircraft and reports on the FlightAware side. Best with two receivers on one antenna through a splitter and fa-funnel on both, with one page set to compare against the other. |
| Tuning gain, sample rate or preamble filter | Aircraft per hour on both sides. More messages from the same aircraft change little; more aircraft at the edge of range is the real gain. |
| Testing settings that trade sensitivity for false decodes, such as DX mode (`-x`), the whitelist threshold (`-w`) or error correction (`-f`) in airspy\_adsb | Mode S only against Other, and Aircraft passed. Ghosts show up as unverified messages (Messages by type shows which types), or as Mode S only aircraft that never reach FlightAware. |
| Changing hardware (LNA, filter, antenna, cable) | Both sides should move together. A change on the readsb side alone points to the decoder or filtering, not the RF chain. |
| Explaining a gap between graphs1090 or tar1090 and FlightAware's stats page | The two daily tables side by side show at which step the numbers diverge. |
| Checking the feed after an update to readsb, PiAware or the decoder | Track minutes passed and Reports per 1,000 should hold steady; a step change flags a problem. |
| Keeping a history | The daily CSV gives month-over-month comparisons in FlightAware's own UTC days. |
| Checking or tuning a 978 MHz UAT receiver (gain, filter, LNA, splitter) | Ground station uplinks per hour and the share needing error correction. Uplinks don't depend on traffic, so they show a change to the 978 chain even on a quiet day. |
| Comparing two 978 receivers on one antenna | The 978 comparison: aircraft and reports to FlightAware per site, and uplink counts, which should track closely. |
| Understanding the UAT targets you see | Own UAT against rebroadcast: how many targets are TIS-B or ADS-R relays from ground stations rather than aircraft transmitting on 978. |

## How it works

fa-funnel reads two streams side by side and totals them per UTC hour and per UTC day, the same boundaries FlightAware's stats use.

![Where fa-funnel measures: two points between your SDR and FlightAware](images/how-it-works.svg)

Everything after PiAware happens on FlightAware's servers, so fa-funnel can measure up to what is sent but not what FlightAware does with it.

**Decoded side (readsb or dump1090-fa).** fa-funnel connects to the decoder's Beast output on port 30005, like any other client, and counts the same way for either (the page and the log name the one it finds running):

- **Position messages:** ADS-B airborne and surface position messages (DF17 and DF18, type codes 5–18 and 20–22).
- **Aircraft heard:** unique addresses from messages that state them openly: DF11, DF17 and DF18. An aircraft counts as **ADS-B** if it was heard in DF17 or DF18 (ADS-R and TIS-B relays included), and **Mode S only** if it was heard only in DF11. An all-call reply (DF11) must pass its checksum, and every openly stated address (DF11, DF17 or DF18) counts once it has been heard twice within a minute, the same more-than-one-message rule readsb and PiAware apply before they list or report an aircraft. A real aircraft sends many messages a minute, while noise that error correction turned into a valid-looking message gives a random address once. Address/parity replies (DF0, 4, 5, 16, 20, 21) hide the address in the checksum, so even noise decodes to some address. As in readsb and PiAware, such a reply only counts if its address was heard in DF11, DF17 or DF18 within the last minute. Everything that fails these tests is tallied as **unverified replies**.
- Mode A/C replies and the MLAT results the decoder may forward are ignored.

**FlightAware side (PiAware).** fa-funnel starts a private copy of PiAware's faup1090 helper with PiAware's exact command line, reading the same decoder output. faup1090 is the program that builds PiAware's uploads, so its output is what FlightAware receives. FlightAware's developer has noted that [a second faup1090 copy does not interfere](https://discussions.flightaware.com/t/saving-information-transmitted-to-flightaware-locally/15995) with PiAware. From it, fa-funnel counts:

- **Reports:** every summary line faup1090 emits. FlightAware's stats page counts these as "positions reported".
- **Aircraft reported:** unique aircraft in those reports. An aircraft counts as **ADS-B** once one of its reports carries a position, and **no position** if none does. FlightAware's stats page shows nearly the same ADS-B count, to within a few aircraft a day, but a lower Other: on December 10, 2026, fa-funnel counted about 540 aircraft without a position against FlightAware's 389 Other, 24 MLAT and 12 UAT, so about 115 a day fall in no FlightAware category. That is why the page doesn't call them Other. From 1.0.19 the CSV files carry counts meant to show which aircraft FlightAware leaves out (see Table columns).

**978 MHz side.** On a receiver with dump978-fa, fa-funnel does the same for UAT. It reads dump978-fa's raw output (port 30978), which carries both aircraft messages and ground-station uplinks, and runs a private copy of PiAware's faup978 helper. The 978 counts are kept separately and never mixed into the 1090 numbers; [978 MHz (UAT)](#mmgmdmesmtg.23681) below covers them in full.

**Partial periods.** An hour or day counts as partial if the service was not running for all of it, or if either stream was down for more than a minute in it. Shorter drops, such as PiAware restarting a decoder, are listed as routine events and don't count, unless several in the same hour add up to more than a minute. That makes the hour partial, and with it the day. From 1.0.14, a day is no longer held to a minute of short drops in all: PiAware restarts dump978-fa about once an hour on a quiet 978 site, which would otherwise make every 978 day partial. Partial periods show grey in the tables and are left off the charts.

## Right now

The top of the page shows the last few minutes, refreshed every 10 seconds, so you can watch a change take effect without waiting for the next full hour.

| Card | What it counts |
| --- | --- |
| Messages per second | Every Mode S message readsb forwards on its Beast output, noise included |
| Position messages per second | ADS-B position messages decoded |
| Reports to FlightAware per minute | Summary reports from the faup1090 copy |
| Unverified replies per second | Messages not tied to a confirmed aircraft, such as address/parity replies from no recently heard aircraft or an address heard only once; almost always noise |

Each number is the rate over the latest complete 10 seconds, the closest a rate can come to a point-in-time reading, and the same value as the last point of the card's trendline. The trendline shows the last 10 minutes in 10-second steps. Before 1.0.21 the number averaged the last 60 seconds, so it moved more slowly than the trendline. The trendline starts empty after a restart, because these counts are kept in memory only.

**Airspy health.** From 1.0.28, a receiver running the [custom Airspy R2 firmware](https://github.com/cnuwer/airspy-r2-firmware-patches) with its airspy\_stats service also gets an Airspy health table under the cards, and a chip at the top. The counts come from the Airspy itself, in blocks of samples: lost (never sent to the computer), corrupted (sent after being overwritten), late (sent while being overwritten), hot (a sample within 3 dB of full scale, the sign of tuner overload), clip (a sample at the ADC's limits), FIFO and DMA hardware errors, and, from 1.0.31, stall restarts (the firmware found the stream stopped and restarted it; needs firmware with patch 0008, "–" before). From 1.0.32, with firmware that has patches 0011 and 0012, the table also shows the RF level the Airspy measures at its ADC, as the noise level and the level reached in the busiest 1% of the time (aircraft and any interference), in dBFS. From 1.0.33 the noise level is the quietest 10% of the time; 1.0.32 showed the median, which aircraft lift by up to about 2 dB on a busy antenna; the line above the table adds how busy the Airspy's main core is and its DC offset in ADC codes. Each site gets two rows: the last poll (10 seconds) and everything since the Airspy started, with its sample rate, uptime and watchdog resets above the table. The chip reads "Airspy firmware: no lost samples" while the last poll was clean, and turns red for lost blocks, hardware errors, a stalled stream, an Airspy that dropped off USB, or airspy\_stats not updating. With patches 0009 and 0010 every loss and error count stays at 0 on a healthy Airspy, starts and stops included; older firmware also counted a few lost blocks and a clip around a decoder start or stop (the firmware's README explains why). With `--peer`, the comparison site's rows appear too when it has the same setup. To set it up, build airspy\_stats from the firmware repository's `tools` folder and install its `airspy-stats.service`, which keeps the counters in `/run/airspy-stats/stats.json`. **Noise level at the Airspy.** From 1.0.32 the same firmware meter feeds a chart under By hour: the hourly average of the noise level, in dBFS, with the median, the busiest 1% of the hour and the DC offset on hover. The noise level is the quietest 10% of the time (from 1.0.33), which leaves out aircraft, so it doesn't rise and fall with traffic. At a fixed gain it moves with the noise reaching the receiver, so a new antenna, filter, cable or nearby source of interference shows up as a step. With `--peer`, a second chart puts both sites' noise levels together with their difference in dB underneath; the two read alike only at the same gain and the same front end, so compare each site against its own history first. Hours from before the firmware had the meter stay blank, and both charts are hidden while neither site has a reading. Nothing appears without the custom firmware, and fa-funnel checks on every refresh: from 1.0.30 the table and chip show only while an airspy\_stats process is running and its file lists an Airspy that answers the firmware's counters request. Flash an Airspy back to stock, or stop airspy\_stats, and they disappear within seconds; flash the custom firmware again and they return without restarting anything. A receiver that never had the custom firmware has no such file at all, so most fa-funnel users see no change.

**Signal and noise in dB.** From 1.0.35 the table adds two columns in dB. Busiest 1% above noise is the gap between the two levels: how far aircraft, and any interference, rise above the noise. Noise above Airspy's own is the noise level's height over the Airspy's own noise, which has to be measured once, with a 50-ohm terminator in place of the antenna (see below). It shows how much of the noise comes from the antenna side (sky, LNA, cable and any interference) rather than from the receiver, and from it follows the sensitivity the Airspy itself costs, in the Airspy's cost column. That is a range, because the terminator puts out room-temperature noise of its own, which a perfect receiver would see too, and how much of the terminated level is the Airspy's depends on its noise figure. The low end assumes the Airspy's specified 3.5 dB noise figure (given for 42 to 1002 MHz; at 1090 MHz it is likely higher); the high end counts all of the terminated noise as the Airspy's, the most it can cost. With the noise 10 dB above the Airspy's own that is 0.25 to 0.46 dB, at 6 dB 0.65 to 1.3 dB, at 3 dB 1.4 to 3.0 dB and at 1 dB 2.5 to 6.9 dB. A small gap means the receiver's own noise limits what you hear, so more gain ahead of it would help; a large one means it no longer does, so more gain brings no more aircraft. At a fixed gain, a rise in the gap means more noise is arriving from the antenna side. A Signal and noise in dB chart under By hour shows both figures for each hour, with the cost on hover, and with `--peer` two more charts compare the sites. The reference holds only at a fixed gain, and only at the gain, sample rate and decoder it was taken at and, once measured, on that Airspy. With automatic gain (airspy_adsb's default without `-g`, or `-g auto`) the decoder moves the tuner's gain as the input changes, so from 1.0.38 fa-funnel refuses to measure or take a level then, and the page sets aside any reference taken that way. After a change the page says why it isn't in use and the hours get none until it is measured again. Absolute levels in dBm would need a calibrated signal generator, since the Airspy's gain at each setting isn't specified closely enough; differences in dB are what the meter measures reliably.

**Measuring the Airspy's own noise.** With the decoder running and a 50-ohm SMA terminator to hand:

1. Run `sudo fa-funnel --rf-reference measure`. It names the Airspy and its settings, and holds fa-funnel's RF levels back so the terminated minutes stay out of the hours.
2. When it asks, unscrew the antenna cable from the Airspy, fit the terminator and press Enter. It measures for a minute, refuses if aircraft are still coming in (the antenna still connected), and saves the level as the reference, with a note on the charts.
3. When it asks, reconnect the antenna cable and press Enter. It checks that the noise level came back up, then lets RF levels into the hours again.

Decoding stops for the minute or two the antenna is off, and the note marks it on the charts. Ctrl-C stops it at any point. To use a level measured elsewhere, such as on a spare Airspy at the same gain and sample rate, give it in dBFS, for example `sudo fa-funnel --rf-reference -62.2`. The page marks it as entered by hand, and a measurement on the receiver itself replaces it. `sudo fa-funnel --rf-reference none` removes it. Measure again after changing the gain, sample rate or decoder, or the Airspy itself. The reference is kept in `rf_reference.json` in the state directory.

Below the cards, **Latest dozen aircraft reported to FlightAware** lists the newest report for each of the last 12 aircraft: time, address, callsign, altitude and speed as faup1090 sent them, and whether the aircraft has ADS-B data. A new row flashes briefly when it arrives. Aircraft without ADS-B often lack a callsign or speed.

## Today so far: the funnel and the tiles

**The funnel** follows today's traffic in three rows, each comparing like with like:

- **Track** sets the aircraft-minutes in which readsb decoded a position for an aircraft against those minutes in which a position for the same aircraft was also sent to FlightAware. It is the position comparison that matches like with like: PiAware reports even a cruising aircraft about every 30 seconds, so a healthy feed comes close to 100%, and any shortfall is stretches of track that never reached FlightAware.
- **Aircraft** sets the aircraft readsb heard against the aircraft reported to FlightAware, linked by the share passed.
- **Messages** sets the position messages readsb decoded against all reports sent to FlightAware, linked by reports per 1,000 position messages. This is not a loss: PiAware sends a position only when something changes or enough time passes, so most decoded positions are never meant to be sent. The reports are the number FlightAware's stats page counts as positions reported.

Each bar is sized against the first step in its own row, so the rows are not on one scale. A line under the funnel gives the day's unverified replies, which are not counted as aircraft.

The six tiles are running totals for the current UTC day, refreshed every minute. They reset at 00:00 UTC, when FlightAware's day also rolls over. Under each value, an arrow compares today with yesterday at the same point: today's total at the start of the current UTC hour against yesterday's total at that same hour, as a percentage (in points for the two percentage tiles, Track minutes passed and Aircraft passed). The comparison appears once fa-funnel has run for a full day, and the note above the funnel says when either day is partial. From 1.0.13 the tiles leave the comparison out when either day was already partial by that hour, since one side would be short, and when the counts are small: below 20 aircraft the tile gives the difference (▼ 3) rather than a percentage, and a percentage tile built on fewer than 20 says it has too few to compare. The trendline in each tile shows the last 24 complete hours, and the coloured top edge matches the charts: blue for readsb, orange for FlightAware, aqua for a ratio, grey for unverified replies.

| Tile | What it counts | The trendline under it |
| --- | --- | --- |
| Track minutes passed | Aircraft-minutes with a readsb position that also had a position sent to FlightAware | The two minute counts behind the percentage |
| Aircraft heard (readsb) | Unique aircraft readsb decoded today | Split into ADS-B and Mode S only |
| Aircraft to FlightAware | Unique aircraft in today's reports to FlightAware | Split into ADS-B and no position |
| Aircraft passed | Aircraft reported ÷ aircraft heard; falls when the decoder adds noise, even if FlightAware gets the same data | Shown as a percentage |
| Reports to FlightAware | Summary reports sent today; compare with FlightAware's "positions reported" | How many of those reports carried a position |
| Unverified replies (readsb) | Messages not tied to a confirmed aircraft: address/parity replies from no recently heard aircraft, all-call replies that failed their checksum, and any address (DF11, DF17 or DF18) heard only once | Almost always noise; it rises with settings that loosen decoding, such as DX mode |

## Table columns

The daily and hourly tables share the same columns, with headers tinted blue for readsb, orange for FlightAware and aqua for the ratio. The last column below shows the closest figure on FlightAware's stats page, for checking one against the other. The hourly table shows the latest 24 hours; a button under it shows every hour in the chosen range in a scrolling box whose headings stay in view. Every table on the page sorts: click a heading to sort by that column (highest first for numbers, A to Z for text), click again to reverse it, and a third time for the normal order. The daily table, the two-site comparison table, the hourly table and Notes and Eventlog start sorted most recent first. On those, a click on the date or time column shows the oldest first, and a second click goes back. An arrow marks the sorted column, every other row is shaded for easier reading, and the headings work from the keyboard too. Today's row and the All row stay where they are, the sort survives the page's refresh, and the hourly table sorts every hour in the range before showing the first 24, so sorting Track passed lowest-first over 7 days brings the week's worst hours to the top.

| Column | What it counts | Closest figure on FlightAware's stats page |
| --- | --- | --- |
| Aircraft · readsb | Unique aircraft decoded in the period | No equivalent |
| Aircraft · to FA | Unique aircraft in the reports sent | Aircraft reported, Total, minus ADS-B UAT |
| Passed | Aircraft · to FA ÷ Aircraft · readsb | No equivalent |
| Track passed | Aircraft-minutes with a position sent to FlightAware ÷ aircraft-minutes with a readsb position | No equivalent |
| ADS-B · readsb | Aircraft heard in DF17 or DF18 | No equivalent |
| ADS-B · to FA | Reported aircraft with at least one report carrying a position (from 1.0.15; before that, any ADS-B data) | Aircraft reported, ADS-B Mode-S |
| Mode S only · readsb | Aircraft heard only in DF11 or address/parity replies | No equivalent |
| No position · to FA | Reported aircraft with no report carrying a position (from 1.0.15; before that, no ADS-B data) | Aircraft reported, Other plus MLAT (fa-funnel runs about 30% higher; see Aircraft reported under How it works) |
| Position msgs · readsb | ADS-B position messages decoded | No equivalent |
| Reports · to FA | Summary reports sent | Positions reported, Total, minus ADS-B UAT and MLAT |
| With position · to FA | Reports that carried a position | Positions reported, ADS-B Mode-S (fa-funnel runs about 1% higher, as FlightAware counts some of them as Other; 1.0.19 records how many repeat the aircraft's previous position) |
| Decoder | The decoder seen feeding readsb in the period, airspy\_adsb or stream1090; a period that ran both lists both (from 1.0.15) | No equivalent |

The CSV downloads (`hourly.csv`, `daily.csv`) carry more columns: reports with a position (`fa_reports_pos`), reports split by aircraft type (`fa_reports_adsb`, `fa_reports_other`), unverified replies (`rs_ap_unverified`), and the track minutes on each side and in both (`rs_track_min`, `fa_track_min`, `track_min_matched`). Their `partial` column is 1 for a partial period. Rows written before track minutes existed show 0 for them, and the page leaves those hours blank rather than plotting a false 0%. From version 1.0.3 the files also carry message counts by type (see Messages by type), blank for older hours. From 1.0.15 they carry fa\_aircraft\_pos, the aircraft with at least one report carrying a position (close to FlightAware's ADS-B count; FlightAware's Other is lower than the rest), and decoder, the decoder or decoders seen feeding readsb in the period. Both are blank for older rows; before 1.0.15 an aircraft counted as ADS-B if any report carried ADS-B data, so Other ran far below FlightAware's figure. From 1.0.19 they also carry five columns meant to show where FlightAware's Other figures differ: fa\_reports\_pos\_repeat, the position reports that repeat the aircraft's previous position, and, among the aircraft without a position, fa\_nopos\_1report (one report in the period), fa\_nopos\_2to4 (two to four reports), fa\_nopos\_nonicao (non-ICAO addresses, written with a leading \~) and fa\_nopos\_nodata (no identity, altitude, speed or squawk in any report). On the day 1.0.19 is installed, the repeat and no-data columns stay blank. From 1.0.27 the downloads are saved under the site's name, the hostname unless `--name` sets one, so files from two receivers don't overwrite each other: on skyspy they arrive as `skyspy-hourly.csv` and `skyspy-daily.csv` (and `skyspy-uat_hourly.csv`, `skyspy-uat_daily.csv` and `skyspy-mlat.csv`). The files in the state directory and their addresses on the page keep their plain names. From 1.0.32, a receiver whose Airspy runs the custom firmware with its RF meter (patch 0012) also gets rf\_median\_dbfs (the median level, which aircraft lift on a busy antenna), rf\_floor\_dbfs (the quietest 10%, the noise level the page shows from 1.0.33), rf\_top\_dbfs (the busiest 1%), rf\_dc\_codes (the DC offset in ADC codes) and rf\_slices (how many sample slices went into the average). Each is the period's average of the firmware's 10-second readings, weighted by how much it measured; all five are blank for other receivers and for older rows. From 1.0.35 they also carry rf\_ref\_dbfs, the Airspy's own noise level in effect for the period (see Signal and noise in dB), blank without a reference that holds at the period's settings. The noise above the Airspy's own is rf\_floor\_dbfs minus rf\_ref\_dbfs, and the busiest 1% above noise is rf\_top\_dbfs minus rf\_floor\_dbfs.

## Messages by type

From version 1.0.3, fa-funnel counts every message readsb passes on by its type, the downlink format (DF) in its first five bits, and for each type how many were unverified: not tied to a confirmed aircraft. That covers replies from no aircraft heard in the last minute, all-call replies that fail their checksum, and any DF11, DF17 or DF18 address heard only once. This is 1090 MHz only; UAT has no DF.

- **DF0:** short air-to-air (ACAS) reply
- **DF4 / DF5:** altitude and identity (squawk) replies to ground radar
- **DF11:** all-call reply
- **DF16:** long air-to-air (ACAS) reply
- **DF17:** ADS-B
- **DF18:** ADSB w/o transponder, TIS-B & ADS-R
- **DF19:** military extended squitter (not decoded, so never counted as unverified)
- **DF20 / DF21:** Comm-B altitude and identity replies
- **Other:** any other type

The counts appear in four places:

- **Messages by type today**, a table under the daily table: messages, share of all messages, unverified, unverified share and verified (messages minus unverified) for each type. With a comparison site, it adds that site's verified messages and unverified share, and the difference in verified messages. Unverified counts swing with noise from day to day, so verified messages are the fair comparison. It starts sorted by Share, highest first; click another heading to sort by it, and the third click comes back to Share.
- **Messages per hour**, a wide chart after the six hourly charts. Buttons pick the type (All types, DF0 to DF21, Other); it shows all messages and the unverified ones.
- **Both sites**: in the comparison section, verified messages of the same type for both receivers, with a difference line underneath. The type buttons on the two charts move together.
- **The CSV files**: `hourly.csv` and `daily.csv` gain two columns per type, for example `rs_df5` (messages) and `rs_df5_unv` (unverified), plus `rs_df_other` and `rs_df_other_unv`.

Hours recorded before 1.0.3 have these columns blank, and the charts leave them out. The day you install 1.0.3 is only counted by type from that moment, which the table notes. A comparison site needs 1.0.3 too before its columns fill in.

## Daily rhythm

A heatmap of the last 7 UTC days: one row per day, one cell per hour, shaded from low to high on a single blue scale shown under it (in dark mode, brighter means more). Buttons switch between aircraft heard, aircraft reported, track passed, aircraft passed, unverified replies and MLAT sync. Hover a cell, or focus the map and use the arrow keys, to read it. Outlined cells have no complete data, either because the hour has not ended or because it was partial.

The heatmap answers two questions the line charts make hard: whether today's shape matches a normal day, and whether a change shows at every hour or only in some. Traffic mix differs between busy daytime hours and quiet overnight ones, so a change that holds at both is the more convincing. For unverified replies, a rise at every hour, quiet ones included, suggests noise rather than more aircraft.

## The six hourly charts

Each chart plots complete UTC hours over the range picked above them (24 hours, 48 hours, 7 days or 30 days). Blue is always readsb, orange is always what goes to FlightAware, and aqua marks a ratio between the two. The two percentage charts start their axis just below their lowest value, so a dip of a point or two shows clearly; read the axis labels before judging its size. Numbered markers above a chart are your notes, and thin grey lines are events the service recorded (see below). Each line ends in a dot labelled with its latest complete hour; a value too long for the margin is shortened, for example 11.4M. From version 1.0.10, when two lines end close together, their labels are spaced apart in the same order as the dots, and lines that end on the same value share one label. Hover a chart, or focus it and use the arrow keys, to read any hour; the readout appears just above the plot so it never covers the lines, and it also lists any note or event in that hour. A wider Messages per hour chart follows the six (see Messages by type), and any chart opens as a larger image to share (see Sharing a chart).

| Chart | What it shows | What a change usually means |
| --- | --- | --- |
| Aircraft per hour | Unique aircraft heard by readsb, and unique aircraft in the reports | Both lines move with traffic. A widening gap means more aircraft are heard than reported. |
| Aircraft without ADS-B per hour | readsb's Mode S only aircraft, and FlightAware's Other | The chart where decoder differences in address/parity handling show up. |
| Position messages decoded per hour | ADS-B position messages from readsb | Follows traffic and reception. A step change on its own points to RF or decoder settings. |
| Reports sent to FlightAware per hour | PiAware's summary reports | What FlightAware counts as positions. It moves far less than the readsb charts. |
| Track minutes reaching FlightAware | Share of aircraft-minutes with a readsb position that also had a position sent to FlightAware, per hour | Normally close to 100%. A dip means stretches of track that never reached FlightAware, often aircraft at the edge of range with only occasional positions. |
| Aircraft passed to FlightAware | Reported ÷ heard, per hour | Normally steady. A drop means aircraft are heard that PiAware filters out, often noise decoded as aircraft. |

### Notes and Eventlog

When you change something, add a note so the change is marked on the charts:

```
sudo fa-funnel --note "Switched receiver-a to stream1090"
sudo fa-funnel --note "Gain 19 to 18" --at 14:00
```

`--at` takes a UTC time, either `14:00` (today) or `2026-12-04T14:00Z`; without it the note is stamped now. Notes are numbered in order and listed with the events in a table at the bottom of the page. To tie a note to a version, include the number shown at the top of the page, for example --note "1.0.0: gain 19 on both Airspys". They are kept in `notes.csv` in the state directory; to fix or remove one, edit that file.

The service adds its own events to `events.csv`: when it starts and stops, when one of its inputs (readsb, dump978-fa or a faup copy) stays down for more than a minute, and, from 1.0.13, when the 1090 MHz decoder feeding readsb changes between airspy\_adsb and stream1090, or stops, for more than a minute. From 1.0.34 it also records a change in a decoder's settings that holds for a minute, in words such as "airspy\_adsb settings changed: gain 19 → 21; DX mode off", so an experiment is marked on the charts without a note. Each decoder is compared with its own last settings, kept in `decoder_settings.json` in the state directory, so a receiver switched back from stream1090 with a new gain is marked too, and so is a change made while fa-funnel was stopped. The first settings fa-funnel sees for each decoder are listed as a routine event, for the record. A plain restart that takes under a minute is routine; an update stays on the charts. An input back within a minute is a **routine** event: listed in the table in grey, but not drawn on the charts. fa-funnel also reads PiAware's own decoder restarts from its log, such as PiAware restarting dump978-fa after an hour with no UAT aircraft, and lists those as routine too. Each view shows only its own events, plus your notes and fa-funnel's starts and stops; things that happened together share one row, and the table shows the latest 10 with a button for the rest.

### MLAT synchronization

Every 15 minutes PiAware logs a line such as `Server status: synchronized with 612 nearby receivers`. fa-funnel reads these lines from PiAware's log, along with the MLAT positions per minute logged beside them, and keeps them in `mlat.csv`. When it starts, it reads back as far as the system log goes, so the charts can show history from before fa-funnel was installed.

- **Status chip:** the latest reading, or "MLAT not synchronized" when PiAware reports none.
- **Nearby receivers in MLAT sync:** the hourly average. Hovering an hour shows its range, the number of readings and MLAT positions per minute. With a comparison site set, both sites share this chart in their violet and orange.
- **MLAT sync against traffic:** one dot per complete hour, aircraft heard by readsb against the average sync count. When the dots rise and then level off, the description gives the traffic at which the count stops rising and the level it holds above that, and a dashed line shows the fit. On the December 2026 receivers the count rose with traffic up to about 500 aircraft an hour, then held at about 610–630 on both sites, which looks like a limit on FlightAware's side rather than anything at the receiver. Without a clear levelling off, the description gives the correlation (r) instead.
- **Heatmap:** "MLAT sync" shows the count hour by hour across the week.

The count depends on aircraft heard in common with other receivers and on how FlightAware's servers group receivers into regions, which FlightAware rebalances from time to time; FlightAware describes the number as a maximum, not a total. Reading the log needs the `SupplementaryGroups=systemd-journal` line in the service unit; without it, the page says the log is not readable. From 1.0.15, two more charts show MLAT positions per minute and the Mode S aircraft MLAT is using, as hourly averages from the same log lines; with a comparison site, each shows both sites with a difference line.

### Sharing a chart

Every chart, including the comparisons, the MLAT charts and the heatmap, can be opened as a larger static image to post elsewhere, much like clicking a graph in graphs1090. Click the chart with a mouse, press Enter while it has focus, or use the ⤢ button in its top-right corner (on a phone, tapping the chart still shows its readout, so use the button).

The image is drawn again at 1,000 pixels wide and saved at twice that resolution, in the page's current light or dark colours. At the top it shows the site and the chart's title, then a line saying what the chart covers: the range picked on the page (for example Last 7 days), the step (one point per UTC hour) and the exact UTC span. The heatmap always says Last 7 days, since it doesn't follow the range buttons. Then come the chart's description and legend, the chart itself, and below it a line explaining grey event lines if there are any, your notes in that range, and the fa-funnel version and when the image was made. Hover readouts are not part of it.

Use **Download PNG** to save it (the file name has the site, band, chart and date), or right-click or long-press the image to copy or save it. A **Copy image** button appears only where the browser allows it, which means pages served over HTTPS or from the same computer; on a plain http address on your network, right-click and copy instead.

### Copying a table as Markdown

From version 1.0.16, every table (By day, Messages by type, the side-by-side daily table, Compare periods, the hourly table, Notes and Eventlog, and Ground stations heard) has a Copy as Markdown button under it. It copies the table as it appears, in its current sort and with only the rows on screen, as a Markdown table that Discourse forums such as FlightAware's show as a table. A two-row header becomes one line per column, for example Aircraft to FA · receiver-a. A bold title goes above the table, and a line below gives the fa-funnel version, the site and the UTC time it was copied.

Browsers allow direct copying only on pages served over HTTPS or from the same computer. On a plain http address on your network the page tries an older copy method, and if the browser blocks that too, it shows the Markdown in a box, already selected, for you to copy by hand. Close puts the button back.

## Reading the funnel

A change that shows on the readsb side but not on the FlightAware side has not reached FlightAware. These patterns cover most of what you will see:

| Pattern | Likely cause | What to check |
| --- | --- | --- |
| readsb charts up, FlightAware charts flat | Extra messages from aircraft already being tracked | Aircraft per hour: did the aircraft count rise, or only the message count? |
| Mode S only up, Other flat, Aircraft passed down | Ghost addresses that PiAware filters out, for example from DX mode, a low whitelist threshold or aggressive error correction | Unverified replies on the page, and single-message tracks in graphs1090 |
| ADS-B · readsb well above ADS-B · to FA | ADS-B addresses heard more than once that PiAware never reports, often corrupted messages that error correction repaired to the wrong address | sudo fa-funnel --check 60: the ADS-B addresses readsb heard that faup1090 never reported |
| ADS-B steady or up, Mode S only and Other down | Decoder dropping address/parity replies (DF5, DF20, DF21) | Messages by type on this page |
| Both sides down together | Reception: gain, LNA power, filter or antenna | Signal and range graphs in graphs1090 |
| Aircraft passed steady, track passed down | The same aircraft reach FlightAware, but with gaps in their tracks: more positions decoded only now and then, typically at the edge of range | Signal and range graphs in graphs1090; the same hours on the comparison site |

Traffic mix changes through the day, so compare the same UTC hours across days, not one evening against the next morning. For a fair A/B test of a decoder or setting, run two receivers on one antenna through a splitter and install fa-funnel on both.

Since April 2025, [FlightAware's site ranking no longer counts Other aircraft](https://blog.flightaware.com/ads-b-network-news-april-2025). FlightAware describes that data as often unreliable. Gains or losses in Other still show on the stats page but do not move your rank.

**Worked example: stream1090 vs airspy\_adsb.** In December 2026, two Airspy R2s on one antenna both ran airspy\_adsb for a baseline day (December 7 UTC); then one switched to stream1090 for the next full UTC day (December 8) while the other stayed on airspy\_adsb. The control receiver ran airspy\_adsb with DX mode (`-x`), which may add some bogus Mode S messages to its side. The figures are the Effect column of Compare periods, with December 7 as the baseline and December 8 as the test: how far the switched receiver moved against the control between the two days. The full table is pictured under Compare periods.

| Measure | Effect, stream1090 day against baseline day |
| --- | --- |
| Verified DF17 messages | +15.7% |
| Verified DF11 messages | +13.6% |
| Verified DF5, DF20 and DF21 messages | −46.7%, −69.4% and −99.1% |
| Mode S only aircraft heard | −92.1% |
| Track minutes sent to FlightAware | +3.4% |
| Position reports sent to FlightAware | −1.6% |
| Reports without a position sent to FlightAware | −48.0% |
| Aircraft reported to FlightAware | −6.1% |
| MLAT positions per minute | −10.1% |

On that day, the receiver on stream1090 decoded more DF17 and DF11 messages than the control, and far fewer DF5, DF20 and DF21 replies. At FlightAware, track minutes rose 3.4% while position reports fell 1.6%. Reports without a position fell by about half and aircraft reported by 6.1%, in line with 92% fewer Mode S only aircraft heard. It reflects one site on one day: gain, DX mode, antenna position and the decoder versions in use all affect the result.

## Comparing two receivers

The fairest test of a decoder or setting is two receivers on one antenna through a splitter, one changed and one left alone. With fa-funnel on both, one page can show the other site beside its own:

1. Install this version on both receivers. Your browser reads the other site's data directly, which needs the current version at both ends. The comparison chip says when the two run different versions.
2. On the receiver whose page you will open, list the other sites in `/etc/fa-funnel/peers`, one per line: the page address and, if you like, a name for the menu.

```
sudo mkdir -p /etc/fa-funnel
printf '%s\n' 'http://skyspy:8091 skyspy' 'http://eyeinthesky:8091 eyeinthesky' | sudo tee /etc/fa-funnel/peers
```

No restart is needed. fa-funnel reads the file again when it changes, and the page's **Compare with** menu, under the title, lists the sites within a minute. A line naming the computer the file is on is skipped, so one file can be copied to every site. `#` starts a comment. The page names the file next to the menu (hover for the format), and before any site is listed it shows the same hint in the menu's place, so nobody needs this guide to find it.

**Choosing a site.** The first site is the default. The menu switches to another, or to "no other site" to hide the comparison. Your browser remembers the choice, and the address carries it as `?peer=eyeinthesky`, so a saved link opens on the same comparison. The comparison is always one site at a time, beside your own.

**The older way.** Before 1.0.37 there was a single `--peer` option in `/etc/default/fa-funnel`, such as `FA_FUNNEL_OPTS="--peer http://otherbox:8091"`. It still works and can be repeated. Sites given that way come first in the menu, and a site in both keeps the name the file gives it.

The page then shows a chip saying whether the other site is reachable, a daily table with both sites side by side (each site's decoder, aircraft, track minutes, position reports, and reports and aircraft without a position, sent to FlightAware, and verified messages and Mode S only aircraft, each with the difference, plus unverified replies), and hourly charts on the same hours: aircraft reported, track minutes sent to FlightAware, position reports and reports without a position sent, ADS-B aircraft and Mode S only aircraft heard, Other aircraft reported, position messages decoded and unverified replies, plus a wide chart comparing verified messages by type. Under each chart a difference line shows the gap between the sites hour by hour (in percent, or as a count where the numbers are small), so a gap of a percent or two shows even when the two lines lie on top of each other. Track minutes are the fairest single measure of which receiver gives FlightAware more: the same aircraft, covered for more of their time in range. In these charts violet is the site you are viewing and orange is the other, kept apart from the blue and orange that mean the decoder and FlightAware. The two sites don't need the same decoder: a readsb site and a dump1090-fa site compare the same way, and charts that name a decoder say "decoder" when the two differ.

![Four hourly charts comparing two receivers on one antenna, each with a line showing the percentage difference between them](images/two-site-charts.png)

*Two receivers on one antenna. At marker 1, receiver-a switched to a different demodulator for one UTC day; the small panel under each chart shows the gap between the two sites hour by hour.*

Differences appear only for days both sites recorded in full. If either site lost more than a minute of data during a day, from an outage or a longer restart, the two totals cover different spans of time, so the table greys that row and leaves the difference out. From version 1.0.13, a restart that takes under a minute, such as installing an update, doesn't count: the hour and day stay complete, just as they already did when an input dropped and came back within a minute.

Because your browser fetches the other site, it must be able to reach both addresses; a hostname that resolves only on the receivers' own network will not work from elsewhere. Each page labels itself with its computer's hostname, and `--name` sets a different label.

### Compare periods

From version 1.0.16, a Compare periods table under the daily tables sets a group of baseline days against a group of test days. Click a day once to mark it Baseline, again to mark it Test, and a third time to leave it out. Only complete days are offered (with a comparison site, days both sites recorded in full), up to the latest 31, and each day shows the decoder each site ran when that was recorded. Your picks stay in that browser, separately for 1090 and 978. Clear empties both groups.

With a comparison site, each measure has four figures: the gap between the two sites over the baseline days, the same gap over the test days, the Effect, and each site's average per test day. The Effect is (1 + test gap) ÷ (1 + baseline gap) − 1: how far this site moved against the other between the two periods. Both sites hear the same traffic, so busy and quiet days cancel out, and so does any small standing difference between the boxes, such as a cable or a splitter port. Without a comparison site the table is a plain before-and-after per day, and changes in traffic show up in it.

![The Compare periods table with one baseline day and one test day picked, showing each measure's gap in both periods and the Effect](images/compare-periods.png)

*The same two receivers, with an ordinary day as the baseline and the one-day switch as the test. Dashes mark figures that version of fa-funnel didn't record yet.*

Pick by decoder (1090 only) fills both groups for you: Baseline gets the complete days on which both sites ran the same decoder all day, and Test the days on which they ran different ones. Days that switched partway are left out. It is greyed until both kinds of day have been recorded, which starts with version 1.0.15. Without a comparison site it sets days on the most-used decoder against days on any other.

The measures are the FlightAware ones (track minutes; aircraft, ADS-B aircraft and aircraft without a position; reports with and without a position, and all reports), the readsb ones (verified messages, in total and by type; ADS-B and Mode S only aircraft heard; position messages decoded; unverified replies) and MLAT (positions per minute, Mode S aircraft used and receivers in sync, as averages of the hourly readings). On 978 they are track minutes, own-UAT aircraft reported, reports, position reports, own-UAT aircraft heard, aircraft messages and ground station uplinks. Counts are summed over whole UTC days. A dash means a figure wasn't recorded on every picked day: counts by message type start with version 1.0.3, and the ADS-B and Other aircraft split with 1.0.15.

## Switching a receiver between airspy\_adsb and stream1090

stream1090 is a demodulator, not a decoder. It finds messages in the Airspy's samples and hands them to readsb, usually on readsb's raw input port 30001. readsb then decodes them and serves its Beast output on port 30005, just as it does with airspy\_adsb. fa-funnel reads only that output and its own faup1090 copy. A receiver can therefore switch decoders in either direction with no change to fa-funnel's options, and its history carries on in the same files. Only one program can open the Airspy at a time, so a switch means stopping one decoder and starting the other.

**Works the same with either decoder:**

- the funnel and tiles
- the hourly and daily tables, including track minutes
- the hourly charts and the heatmap
- Messages by type
- the comparison site
- --check
- the MLAT section, which reads PiAware's log
- everything on the 978 view

**What changes, and what to do about it:**

- **The lost-buffers chip.** The chip reads airspy\_adsb's stats file. From version 1.0.11, fa-funnel shows it only while an airspy\_adsb process is running. When you switch to stream1090, the chip goes away within seconds. That happens even though airspy\_adsb's last file can stay in `/run/airspy_adsb` until a reboot. When you switch back, the chip returns within about a minute, the next time airspy\_adsb writes its file. fa-funnel's options don't change, and its log notes each change, for example "airspy\_adsb is not running; lost-buffers chip hidden". A red "airspy\_adsb stats not updating" therefore means airspy\_adsb is running but has stopped writing its file. If airspy\_adsb stops without a switch, the chip disappears too, so watch messages per second for that. Some systems hide other users' processes (`/proc` mounted with `hidepid`). There fa-funnel can't see airspy\_adsb and goes by the file alone, so delete `/run/airspy_adsb/stats.json` when you switch. Use `--airspy-stats none` only for a receiver that stays on stream1090 for good.
- **Unverified replies mean something different.** airspy\_adsb passes readsb what it finds and leaves readsb's checks to sort out the noise. Its unverified counts therefore show how much junk reached readsb. stream1090 runs its own checks before readsb sees anything, so a stream1090 receiver shows fewer unverified replies because stream1090 filtered them out. That says nothing about better reception. Messages per second compare two different filters for the same reason. Between a stream1090 receiver and an airspy\_adsb one, the unverified chart and the unverified figures in the daily table measure the filters, not the signal. Judge the two by what reaches FlightAware: track minutes first, then aircraft and reports. Then check verified messages, which from 1.0.13 the Messages by type table, the both-sites type chart and the two-site daily table show directly.
- **Messages by type will differ by design.** In the December 2026 trial, stream1090 decoded more DF17 and DF11 messages than airspy\_adsb. It passed on far fewer DF5, DF20 and DF21 replies, though (see the worked example under Reading the funnel), and DF16 replies also went missing. After each switch, check those rows in the Messages by type table, or pick them on its chart, to see whether that still holds for the stream1090 release you run. FlightAware counts aircraft known only from these replies as Other, so losing the replies mostly costs Other aircraft. FlightAware's ranking doesn't count Other. MLAT for aircraft without ADS-B also works from these replies, so check the MLAT chart as well.
- **MLAT has to resynchronize.** Each decoder timestamps messages with its own clock, so after a switch FlightAware's MLAT server has to synchronize the receiver again. The MLAT chart can dip in the hour of the switch. Sometimes a receiver's MLAT peers stay low after a decoder change while the other site holds steady. If that happens, search PiAware's log for mlat-client warnings about timestamps with `journalctl -u piaware | grep -i mlat`.

**For each switch:**

1. Switch at 00:00 UTC (7 pm EST, 8 pm EDT) where you can. readsb keeps running through a decoder switch, so fa-funnel's connection never drops and nothing marks the hour or day as partial. If you switch in the middle of a day, that day's row mixes both decoders but still looks complete, in the daily table and the comparison alike. If you switch at the day boundary, each UTC day belongs to one decoder. If the switch also restarts readsb, keep the restart under a minute, since a longer gap marks that hour and day partial.
2. Stop one decoder and start the other. fa-funnel needs no change, because the lost-buffers chip follows airspy\_adsb by itself.
3. Add a note on the receiver you switched and on the comparison site. Each page shows only its own notes, so the switch is otherwise unmarked on the other site's comparison charts. From 1.0.13 the switched receiver also records an event by itself, such as "1090 MHz decoder changed: airspy\_adsb → stream1090", once the new decoder has run for a minute; a note still says what changed and why. For example, on the receiver you switched:

   ```
   sudo fa-funnel --note "receiver-a: airspy_adsb -> stream1090 (10->48, gain 19)"
   ```

   and on the other receiver:

   ```
   sudo fa-funnel --note "receiver-a switched to stream1090"
   ```

   If you add a note after the switch, give the time of the switch in UTC with `--at`, for example `--at 00:00`.
4. Check the page a few minutes later. readsb should show as connected and messages per second should be back. You should see "Airspy lost buffers: 0" on airspy\_adsb, or no Airspy chip on stream1090. From 1.0.15 the Decoder chip names the decoder now running. For a first side-by-side look, run `sudo fa-funnel --check 60` on both receivers at the same moment.
5. Once a full UTC day has run on each decoder, open Compare periods on the page and use Pick by decoder: the Effect column then gives each measure's change between the two decoders with traffic taken out (see Compare periods).
6. Compare whole UTC days. Find each stream1090 day's gap to the other site. Then set it against the gap on days when both receivers ran airspy\_adsb, as the worked example does. Two receivers on one splitter differ by a percent or two even on identical settings. Swapping back and forth gives you several days of each kind, which averages out differences in traffic from one day to the next.

## 978 MHz (UAT)

If the receiver also runs dump978-fa and PiAware feeds its UAT data, a switch at the top of the page (1090 MHz / 978 MHz UAT) shows every section for 978 MHz: the live cards, the funnel, the tiles, the daily table, the heatmap, the hourly charts and the two-site comparison. The choice is kept in the page address (`#978`), so a bookmark opens straight to it. Your notes appear on both views, and each event on the view it concerns. MLAT and messages by type belong to 1090 MHz, so their sections appear only on the 1090 view.

fa-funnel finds 978 on its own. On a receiver without dump978-fa, it logs one line saying 978 MHz stays off, writes no 978 files and hides the switch. To leave 978 out entirely, add `--no-uat` to the options.

### What fa-funnel reads on 978

**Decoded side (dump978-fa).** fa-funnel reads dump978-fa's raw output on port 30978, where each line is one message:

- Lines starting with `-` come from aircraft, or from ground stations relaying aircraft. The address qualifier in the first byte sorts them into **own UAT** (an aircraft or vehicle sending its own ADS-B, including anonymous addresses, surface vehicles and fixed beacons) and **rebroadcast** (TIS-B targets, which ground stations build from radar, and ADS-R relays of 1090 MHz aircraft). A message counts as a position when it carries a latitude and longitude.
- Lines starting with `+` are FIS-B uplinks from ground stations. Each carries the station's position, which identifies the station.
- Every line also records how many errors dump978-fa corrected (`rs=`) and the signal level (`rssi=`, in dBFS).

**FlightAware side (faup978).** fa-funnel runs a private copy of PiAware's faup978 helper with PiAware's own command line (`faup978 --connect localhost:30978`). faup978 gives an aircraft's address type only in its first report, so fa-funnel remembers it for the later ones. Some faup978 lines are missing a tab after one field, which would shift every field after it; fa-funnel repairs that before reading the line.

All 978 counts are kept apart from the 1090 numbers, in `uat_hourly.csv`, `uat_daily.csv` and `uat_state.json`.

### Right now on 978

| Card | What it counts |
| --- | --- |
| Aircraft messages per minute | UAT messages from aircraft and rebroadcasts |
| Ground station uplinks per second | FIS-B broadcasts decoded, steady whatever the traffic |
| Reports to FlightAware per minute | faup978's summary reports |
| Aircraft signal | Average signal of aircraft messages over the latest 10 seconds, in dBFS |

The latest-reports table labels each aircraft **UAT ADS-B** or **TIS-B / ADS-R**.

Below it, **Ground stations heard (last 10 minutes)** lists every station heard: a number (Station 1 is the nearest; from 1.0.13 positions aren't shown), its distance from the receiver, uplinks per minute averaged over 10 minutes, average signal, the share of uplinks needing error correction, and when it was last heard. Distances are worked out from the receiver position in PiAware's faup1090 command line and rounded to the nearest 10 nm before they leave the receiver. Exact distances to known stations would pinpoint the receiver in a screenshot. With rounded distances and no station positions, a screenshot doesn't say where to measure from either. The table is never shared with a comparison site.

### Funnel, tiles and table on 978

The funnel has the same three rows as on 1090 (track minutes, aircraft and messages), with dump978 in place of readsb. The aircraft and track rows count only aircraft sending their own UAT, because PiAware doesn't forward TIS-B or ADS-R rebroadcasts to FlightAware. The line under the funnel gives how many rebroadcast targets were heard, and how many ground stations and uplinks were heard today.

| Tile | What it counts | The trendline under it |
| --- | --- | --- |
| Track minutes passed | Aircraft-minutes with a dump978 position that also had a position sent to FlightAware | The two minute counts behind the percentage |
| UAT aircraft heard (dump978) | Unique aircraft sending their own UAT today | Rebroadcast targets heard, counted apart |
| UAT aircraft to FlightAware | Unique aircraft in today's faup978 reports | A reminder that rebroadcasts are not forwarded |
| UAT aircraft passed | UAT aircraft reported ÷ UAT aircraft heard | Shown as a percentage |
| Reports to FlightAware | Summary reports sent today | How many carried a position |
| Ground station uplinks | FIS-B uplinks decoded today | How many stations, and the share needing correction |

| Column | What it counts | Closest figure on FlightAware's stats page |
| --- | --- | --- |
| Own · dump978 and Own · to FA | Aircraft sending their own UAT, on each side | No equivalent |
| Passed | Own · to FA ÷ Own · dump978; rebroadcasts are left out because PiAware never forwards them | No equivalent |
| Track passed | Aircraft-minutes with a position sent to FlightAware ÷ aircraft-minutes with a dump978 position | No equivalent |
| Rebroadcast · dump978 and Rebroadcast · to FA | TIS-B and ADS-R targets, on each side | No equivalent |
| All targets · dump978 | Own and rebroadcast targets together: unique addresses decoded in the period | No equivalent |
| All targets · to FA | Unique aircraft in faup978's reports | Aircraft reported, ADS-B UAT |
| Reports · to FA | Summary reports sent | Positions reported, ADS-B UAT |
| Uplinks | Ground station uplinks decoded | No equivalent |

The 978 CSV files add the aircraft message count (`rs_messages`), position messages (`rs_positions`), messages needing correction (`rs_fec`), average aircraft signal (`rs_rssi_avg`), uplinks needing correction (`up_fec`), stations heard (`up_stations`), reports with a position (`fa_reports_pos`), and the same three track-minute columns as on 1090.

### Charts and heatmap on 978

| Chart | What it shows | What a change usually means |
| --- | --- | --- |
| UAT aircraft per hour | Aircraft sending their own UAT: heard by dump978, and in the reports to FlightAware | Follows traffic, which on 978 is mostly general aviation |
| Rebroadcast targets per hour | TIS-B and ADS-R targets heard by dump978; PiAware forwards none of them | Follows radar and ADS-R coverage around the ground stations |
| Track minutes reaching FlightAware | Share of aircraft-minutes with a dump978 position that also had a position sent to FlightAware | Normally close to 100%; a dip means stretches of track that never reached FlightAware |
| Reports sent to FlightAware per hour | faup978's summary reports | What FlightAware counts under ADS-B UAT |
| Ground station uplinks per hour | FIS-B uplinks decoded | Should stay nearly flat; a drop points to the 978 chain, not to traffic |
| Aircraft messages needing error correction | Share of aircraft messages dump978 repaired | A rise means weaker signals or more interference |

The heatmap on 978 offers UAT aircraft heard, UAT aircraft reported, track passed, aircraft passed and ground station uplinks. Uplinks are the measure to use for spotting reception trouble at particular hours.

### Reading the 978 numbers

In the US, UAT is used by aircraft that stay below 18,000 feet, mostly general aviation. So 978 traffic is light and swings with the weather and the time of day, and small counts move a lot from hour to hour. The ground station uplinks are the steady reference.

| Pattern | Likely cause | What to check |
| --- | --- | --- |
| Uplinks and aircraft both down | Reception: antenna, filter, splitter, LNA, dongle or gain | Signal and correction share in the ground-station table; the same hours on the other site |
| Aircraft down, uplinks steady | Less traffic: weather, night, a quiet day | The same hours on earlier days in the heatmap |
| Share needing error correction rising | Weaker signals or interference | The aircraft signal card and the ground-station signal column |
| One station near 0 dBFS with many corrections | That station may be overloading the dongle | A lower gain; ground stations and aircraft transmit in separate UAT time slots, so a strong station does not cover aircraft messages |
| Many rebroadcast targets | TIS-B and ADS-R coverage near busy airspace; normal | Nothing to fix: PiAware doesn't forward rebroadcasts, so they never reach FlightAware from this receiver |

### Comparing two sites on 978

With a comparison site set and dump978-fa on both receivers, the 978 view adds a daily table (aircraft, track minutes and reports sent to FlightAware, plus uplinks, for each site) and six hourly charts covering the same hours, each with a line showing the difference between the sites. Both receivers hear the same ground stations, so their uplink counts should track closely; a steady gap points to one site's 978 chain, such as its dongle, gain or splitter port. As on 1090, differences appear only for days both sites recorded in full.

### Limits on 978

- MLAT does not apply: UAT aircraft broadcast their own positions, and FlightAware's MLAT works on 1090 MHz Mode S.
- PiAware restarts dump978-fa when it has had no UAT aircraft for about an hour, so on a quiet night it does so roughly every 65 minutes. Each restart takes about ten seconds; fa-funnel lists it as a routine event and doesn't count it against the hour.
- PiAware doesn't forward TIS-B or ADS-R rebroadcasts. On the first full day of data, faup978 sent no rebroadcast reports on either receiver while dump978-fa heard 19 to 68 rebroadcast targets an hour. So aircraft passed and track passed on 978 count own-UAT aircraft only, and the rebroadcast figures show what the receiver hears, not what FlightAware gets from it.
- Signal values are on dump978-fa's own scale (dBFS relative to the dongle's full scale). Compare them within one receiver over time rather than between different dongles.
- The `--check` option covers 1090 MHz only.
- Versions 1.0.15 to 1.0.18 stopped counting faup978's reports at the first one carrying a position after each start, so the 978 FlightAware figures those versions recorded are too low. 1.0.19 fixes this; dump978-fa's own counts were not affected.

## Running with dump1090-fa

From 1.0.37, fa-funnel works with FlightAware's dump1090-fa as well as readsb, with nothing to set. Both serve the same Beast frames on port 30005, both mark the MLAT results they forward the same way, and PiAware runs the same faup1090 against either, so every count means the same thing on both. What changes is the name: the page title, labels, chips, log and `--check` say dump1090-fa, and `--check` reads `/run/dump1090-fa/aircraft.json`.

- **Which decoder.** fa-funnel looks for a running readsb or dump1090 process every 10 seconds. Where the system hides other users' processes, it goes by which decoder's `aircraft.json` is being written. A fork that replaces the dump1090-fa program, such as dump1090x, shows as dump1090-fa; one installed under its own name shows that name. If both run at once, it goes by which one's `aircraft.json` is being written. If it still can't tell, or the decoder runs on another computer, the page says "decoder"; `--decoder-name` sets the name by hand. A switch from one decoder to the other is recorded as an event.
- **Airspy.** With airspy-conf, airspy\_adsb feeds dump1090-fa (set to `--net-only`) the same way it feeds readsb, so the decoder chip, the lost-buffers chip and the Airspy health card work the same.
- **Options.** `--decoder-host` and `--decoder-port` replace `--readsb-host` and `--readsb-port`; the old names still work. The CSV files keep their column names (`rs_aircraft` and the like), so history carries over and older comparison sites still read them.

## Accuracy and limits

The daily "Reports · to FA" should land within a fraction of a percent of FlightAware's "positions reported" total minus ADS-B UAT and MLAT for the same UTC day. On Dec 7 and 8, 2026 it matched within 0.03–0.11% on both receivers, with either decoder. Split the way FlightAware splits it, "With position · to FA" ran 1.1–1.4% above FlightAware's ADS-B positions and the reports without a position 4–6% below its Other positions, because FlightAware moves positions it discards into Other.

Known reasons the two can differ:

- **UAT is counted separately.** 978 MHz data reaches FlightAware through PiAware's faup978, not faup1090. The 1090 view leaves it out; the 978 view covers it.
- **FlightAware's MLAT is not counted.** MLAT positions are computed on FlightAware's servers, and aircraft they locate move from Other to MLAT on the stats page.
- **FlightAware reclassifies some data.** It [discards positions that are unrealistically far from the receiver](https://blog.flightaware.com/ads-b-network-news-april-2025) and counts those aircraft as Other, so set your receiver location accurately.
- **"Other" is derived on FlightAware's side.** It is [total aircraft minus those counted as ADS-B or MLAT](https://discussions.flightaware.com/t/negative-aircraft-reported-other/59955), not a stored count.
- **FlightAware can change a site's upload rate.** The server can tell PiAware to [send more or fewer reports](https://discussions.flightaware.com/t/faup-adjust-upload-rate/85219). fa-funnel's copy never receives that command, so its report count drifts from PiAware's afterwards. Check with `journalctl -u piaware | grep -i -E "faup_adjust|adjusting message rate"`. No output means no adjustment in the log history you have; `journalctl -u piaware | head -2` shows how far back that goes.
- **Hourly report counts can differ slightly from PiAware's.** The copy starts at a different moment, so its report timing for each aircraft is offset. Daily totals largely even this out.
- **Track minutes count the minute a position was decoded. **A FlightAware report says how old its position is, so fa-funnel files each reported position under the minute it was decoded, not the minute the report arrived, and, from version 1.0.9, counts every report and its aircraft, with or without a position, in the hour and day of the newest data the report carries, since PiAware gives each value in a report its age. Without that, a report sent just after an hour ends, carrying only data from before it, counts an aircraft in an hour in which readsb never heard it. Before 1.0.9 that happened to reports without a position, and in quiet overnight hours it could push Aircraft passed over 100%. A closed hour or day stays open for three more minutes to take late reports before its row is written, so the newest row appears a few minutes after the hour. The minute in progress may not have its report yet, which lowers today's running figure very slightly. On 978, only own-UAT positions count toward track minutes, since rebroadcasts never reach FlightAware.

**FlightAware likely filters more than it documents.** The points above are only the published rules. FlightAware does not tell a feeder which reports it accepted, rejected or reclassified, and its server-side checks are not public. Any shortfall between fa-funnel's FlightAware side and the stats page may come from rules no feeder can see.

The filtering fa-funnel does capture is PiAware's own. Because it runs the same faup1090 code on the same data, PiAware's local checks before upload are already reflected in the FlightAware-side counts. Everything after the upload is outside its view: fa-funnel shows what was sent, and only FlightAware's stats page shows what was credited.

## Install, check and remove

fa-funnel is one Python script (`fa-funnel.py`, standard library only, Python 3.8 or later) and one systemd unit (`fa-funnel.service`). It needs a decoder with a Beast output on port 30005 (readsb or dump1090-fa) and a running PiAware. It changes nothing in the decoder, PiAware or graphs1090.

Get both files from the [GitHub repository](https://github.com/cnuwer/fa-funnel), by cloning it or downloading the two files, then run these commands in the folder that holds them:

1. Install and start it:

```
sudo install -m 755 fa-funnel.py /usr/local/bin/fa-funnel
sudo install -m 644 fa-funnel.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fa-funnel
```

2. Check the log with `journalctl -u fa-funnel -f`. You should see a line naming the version and the page address (fa-funnel \<version>: web page on …), then `connected to readsb Beast output` (or `dump1090-fa`), then `started faup1090 copy:` followed by PiAware's own faup1090 command line.
3. Open `http://<your receiver>:8091/`. The live cards and tiles fill straight away; the charts and heatmap start after the next full UTC hour, changes against yesterday appear after a full day, and the first day shows as partial.

On a receiver with 978 MHz, the log also shows `connected to dump978-fa raw output` and `started faup978 copy:`. On one without dump978-fa, a single line says 978 MHz stays off until it appears, and another notes once that PiAware's faup978 is not running.

The service runs as PiAware's `piaware` user, with read access to the system log for the MLAT readings and PiAware's decoder restarts. Data lives in `/var/lib/fa-funnel`: `hourly.csv`, `daily.csv`, `mlat.csv` (MLAT sync readings), `notes.csv` (your notes), `events.csv` (the service's own events), and `state.json`, which lets a restart resume the current hour and day and keeps the snapshots behind the comparison with yesterday. Two small files sit beside them: version, the version that last ran, which is how updates get marked on the charts, and piaware-restarts.scanned, a marker that PiAware's log has been searched once for its past decoder restarts. The 978 view uses the same names with a `uat_` prefix.

**Retention.** Nothing is deleted by default, and the files grow slowly: about 3 MB a year for `hourly.csv` (most of it the message-type columns) and about 150 KB a year for `daily.csv`. To cap them, add `--keep-days N` (for `hourly.csv`) or `--keep-daily-days N` (for `daily.csv`) to the options described below. Rows that started more than N days ago are then removed at startup and once a day. The MLAT readings in mlat.csv (about 2 MB a year) follow --keep-days too. The same limits apply to the 978 files (`uat_hourly.csv`, `uat_daily.csv`). Whatever the files hold, the page shows the most recent 32 days of hours and 120 days of days.

Options go in `/etc/default/fa-funnel`, all on one line, for example `FA_FUNNEL_OPTS="--peer http://otherbox:8091 --keep-days 90"`; restart the service after changing it. The options are `--port` (default 8091), `--listen` (default all interfaces), `--decoder-host` and `--decoder-port` (default 127.0.0.1 and 30005; `--readsb-host` and `--readsb-port` still work), `--decoder-name` for the decoder's name on the page (default: the one found running), `--uat-host` and `--uat-port` (default 127.0.0.1 and 30978) for dump978-fa, `--no-uat` to leave 978 MHz out entirely, `--no-mlat` to skip reading PiAware's log, `--state-dir`, `--faup-cmd` and `--faup978-cmd` to give the helper commands yourself instead of copying PiAware's, `--peer` for a comparison site (repeatable; the peers file is easier, see Comparing two receivers), `--peers-file` for that file (default /etc/fa-funnel/peers), `--name` for the site name at the start of the page title (default: the computer's hostname), --airspy-stats for the airspy\_adsb stats file behind the lost-buffers chip (default /run/airspy\_adsb/stats.json; none turns the chip off; without an Airspy there is simply no chip, and the chip shows only while airspy\_adsb is running, so a receiver that switches between airspy\_adsb and stream1090 needs no change here), --airspy-health for the airspy\_stats file behind the Airspy health table (default /run/airspy-stats/stats.json; none turns it off; see Right now), --aircraft-json for the decoder's aircraft.json that --check reads (default: the running decoder's, /run/readsb/aircraft.json or /run/dump1090-fa/aircraft.json), and the two retention options, which also apply to `mlat.csv`. Run `fa-funnel --help` for the full list.

**Updating from an earlier version.** Install both files again. Your data stays, and older CSV files gain any new columns automatically. Each version has a number, starting with 1.0.0: the page shows it at the end of the line under the title and in the footer, fa-funnel --version prints it, and the log names it at startup. When a new version starts, the service records "fa-funnel updated to 1.0.0" (with the new number) as an event, so the update is marked on the charts without a note. From 1.0.13, an update no longer makes the hour or day partial, as long as fa-funnel is back within a minute. With a comparison site set, its chip also says when the other site runs a different version.

If you installed from a clone, run `git pull` in its folder first; otherwise download the two files again from the [latest release](https://github.com/cnuwer/fa-funnel/releases/latest). Then, in that folder:

```
sudo install -m 755 fa-funnel.py /usr/local/bin/fa-funnel
sudo install -m 644 fa-funnel.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart fa-funnel
```

If you had added options to the `ExecStart` line of an older unit, move them to `/etc/default/fa-funnel`, since the new unit replaces that line.

**Checking the inputs.** `sudo fa-funnel --check 60` watches readsb and a separate faup1090 copy for 60 seconds while the service keeps running. It then prints frames by Mode S type with the share of each type that could not be tied to a known aircraft, each type's verified frames per second and per aircraft present on average, how many all-call replies failed their checksum or came from addresses heard only once, how many ADS-B addresses were heard only once, the aircraft counted on each side, the ADS-B addresses readsb heard that faup1090 never reported (naming the busiest of those heard more than once), and sample reports from aircraft without a position. It also splits the reports and the aircraft reported into those with a position and those without, which FlightAware's stats page shows as ADS-B (nearly the same count) and Other (a lower count; see How it works). It changes nothing, and it is the first thing to run when a number on the page looks wrong. From 1.0.13 it also reads readsb's aircraft.json every 30 seconds during the run (only at its start and end before 1.0.18) and prints messages per aircraft per second, each aircraft over the time it was in view (median, mean, 90th percentile and busiest) for all aircraft, ADS-B and Mode S only. From 1.0.18 it also splits all-call (DF11) replies by kind of aircraft (ADS-B, Mode S only, and addresses never tied to an aircraft) into those carrying a radar's interrogator code and those with code 0, which are mostly acquisition squitters; Mode S only aircraft are the ones FlightAware positions by MLAT. From 1.0.19 its FlightAware side also counts the position reports that repeat the aircraft's previous position, and splits the aircraft without a position into those with one report, with two to four, with non-ICAO addresses, and with no identity, altitude, speed or squawk. Long runs are fine and change nothing on the receiver, for example an hour in the background with `nohup nice -n 10 fa-funnel --check 3600 > ~/check.txt 2>&1 &`. readsb counts a message toward an aircraft only once it has tied the message to that aircraft, so these rates are verified. Run it on two receivers that share an antenna at the same moment and it shows how much of each decoder's output is usable. It covers 1090 MHz only. The page's Messages by type table and chart keep the same per-type counts hour by hour.

**Why aircraft weren't reported.** From 1.0.22, `--check` ends with a section that replays faup1090's own rules on the messages readsb passes on, taken from the source of dump1090-fa 11.1, which faup1090 is built from. faup1090 learns a new aircraft address only from a clean ADS-B message or a clean DF11 with interrogator code 0 (in practice an acquisition squitter), and keeps it for 60 to 120 seconds after the last one. Until then it rejects that aircraft's radar-triggered DF11s and its address/parity replies (DF0, DF4, DF5, DF16, DF20, DF21). It reports an aircraft only once it's reliable: 2 clean ADS-B messages, 3 clean code-0 DF11s, or 5 accepted messages of any kind, before forgetting it 60 seconds after its last accepted message. The section sorts the aircraft readsb counted, ADS-B and Mode S only, into reported, never learned, learned but never reliable, and reliable but still not reported, with example addresses and the messages faup1090 would have rejected from them. It's a replay, not faup1090's own log: faup1090 also repairs some one-bit errors, which the replay doesn't, so the last group holds what these rules don't explain. From 1.0.23 it also replays the same rules a second time with every clean DF11 taken as interrogator code 0, as a decoder that zeroes the code passes them on, and shows how many of the aircraft never learned or never reliable would then become reliable and so be reported, how many would be learned but still not reliable, and how many would still never be learned (those heard only through address/parity replies). Examples it would bring in are marked. You can run a newer version's check without installing it, for example `python3 /tmp/fa-funnel.py --check 3600`, since a check leaves the service alone.

**What stream1090 would pass on.** From 1.0.24, `--check` also replays the checks stream1090 applies before it passes a message on, taken from its source at commit cba1556 (DemodCore and ICAOCache), on the messages readsb received. stream1090 keeps addresses in a table, active for 10 seconds after they were last seen and trusted for 30 seconds. A new address becomes trusted on a second sighting: within 30 seconds for an ADS-B message or a code-0 DF11, within 2 seconds for a DF11 carrying a radar's interrogator code. An address/parity reply passes only for an active, trusted address; then DF0, DF4, DF16 and DF20 must carry an altitude within 2,000 ft of the aircraft's last one, and DF5 and DF21 the identity code of its previous identity reply (the first one is held back), unless the identical frame arrives again within 2 seconds. The section shows, for each message type readsb counted, the share stream1090 would pass on and why the rest would be dropped (address not active, not trusted, or the altitude or identity check, with its reasons). For Mode S only aircraft it shows how many these rules would trust, and how close together the DF11s of the rest arrived. Run it on a receiver that isn't running stream1090: it shows what stream1090's checks would keep of what that decoder delivered, not what stream1090 would decode, and on a receiver already running stream1090 it tells nothing. Timing comes from the receiver's 12 MHz timestamps when they track the clock, arrival time otherwise; stream1090's repairs of damaged frames aren't replayed.

**Do the replies carry the aircraft's own values.** From 1.0.25, `--check` ends with a section that compares the address/parity replies readsb counted with values no decoder's checks have touched. DF0, DF4, DF16 and DF20 altitudes are compared with the aircraft's ADS-B barometric altitude from the 5 seconds before (within 200 ft, 200 to 2,000 ft, over 2,000 ft, not decodable, or no ADS-B altitude to compare with); the not-decodable ones are split into an all-zero altitude field, metric, and invalid Gillham code. DF5 and DF21 identity codes are compared with the code the aircraft sends most often in DF5 over the run, for aircraft with 3 or more, and with its ADS-B Mode A code (type code 28) where it sends one, counting how many of the code's 13 bits differ. DF21 is also compared with the code the aircraft sends most often in DF21. This tells whether replies that fail stream1090's altitude or identity check carry the aircraft's real values or different ones.

**Comparing two receivers frame by frame.** From 1.0.26, `fa-funnel --capture 900 /tmp/$(hostname).bin` records readsb's output for 15 minutes, starting on the next whole minute, so captures started on two receivers within the same minute cover the same time. `fa-funnel --compare A.bin B.bin --labels stream1090,airspy_adsb` then matches the two files. It lines up the two receivers' clocks on ADS-B messages found once in each file, following slow drift and any step, and finds each frame's exact copy in the other file within 300 microseconds (DF11 by address, since a decoder may zero its interrogator code). It reports, for each message type, the frames tied to a known aircraft in each file, those in both, those in only one, and near copies: a frame of the same type within 15 microseconds in the other file with different bits, the same reply read two ways, with the rate at which such a frame turns up by chance. For DF0, DF4, DF5, DF16, DF20 and DF21 it shows the share of each group that carries the aircraft's own altitude or identity code, as in the --check section above, including both versions of each near copy. A frame in only one file can be a reply the other decoder didn't hear, or heard and didn't pass on. A 15-minute capture from a busy site is around 50 MB, and comparing two takes about a minute and up to 1 GB of memory.

**Backing up, and restoring after a reinstall.** Everything fa-funnel has collected is in `/var/lib/fa-funnel`, and your options are in `/etc/default/fa-funnel`. Those two are all you need to keep; the script and service file can be installed again from the GitHub repository. Nothing is deleted on its own, so a copy of those two holds the whole history. To make one:

```
sudo tar czf ~/fa-funnel-backup-$(date +%F).tar.gz /var/lib/fa-funnel /etc/default/fa-funnel
```

There's no need to stop the service, and stopping it for more than a minute would mark the current hour and day partial. Its state file is replaced in a single step, and the CSV files only change in the first few minutes after each hour starts, when the finished hour is written, so run the backup between about :10 and :50 past the hour. Then copy the file somewhere other than the receiver itself: the other receiver, a NAS or a USB stick.

To restore on a freshly installed system:

1. Install PiAware, your decoder (readsb or dump1090-fa) and dump978-fa as before, so the `piaware` user exists.
2. Install fa-funnel as described above, then stop it with `sudo systemctl stop fa-funnel`.
3. Unpack the backup, give the files back to the `piaware` user (its user number may differ on the new system), and start the service:

```
sudo tar xzf fa-funnel-backup-2026-12-06.tar.gz -C /
sudo chown -R piaware: /var/lib/fa-funnel
sudo systemctl start fa-funnel
```

The hours while the receiver was being rebuilt show as missing or partial. Add a note so the gap is explained on the charts, for example `sudo fa-funnel --note "1.0.2: OS reinstalled"`.

To remove it:

```
sudo systemctl disable --now fa-funnel
sudo rm -f /usr/local/bin/fa-funnel /etc/systemd/system/fa-funnel.service /etc/default/fa-funnel
sudo rm -rf /var/lib/fa-funnel
```
