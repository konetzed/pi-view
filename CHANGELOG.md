# Changelog

The setup page shows these lines after an upgrade, so keep each one short and in plain words.

## 0.3.13
- The page shows the size of each debug bundle and the total
- Delete buttons for one bundle or problem, or all of them
- Bundles you made yourself are now listed on the page
- New command: pi-view bundles lists the bundles and deletes them

## 0.3.12
- The status box says "No display detected" when the Pi sees no screen on either HDMI port
- pi-view status says the same, and debug bundles record whether a screen was seen

## 0.3.11
- New buttons on the page: turn the TV on, turn it off, switch it to this Pi, and check its power state
- Which HDMI port the Pi is plugged into can be picked on the page
- New command: pi-view tv input switches the TV to the Pi without changing its power
- The page shows what the TV said and when it last changed

## 0.3.10
- Each camera has a Stream choice on the page: Auto, Low, Medium or High
- A camera shows only the streams it has, and High comes with a warning
- The choice stays with the camera when you change layouts, and a backup holds it
- New command: pi-view quality lists the choices and sets one
- Debug bundles say which stream each camera is set to

## 0.3.9
- A full or read-only card no longer stops the Pi from restarting itself after a video decoder crash
- Fixed a player's reply being thrown away when it arrived in pieces, which could look like a stalled tile
- Debug bundles and notes name the right tile (and player log) when a tile has no camera
- Restoring a backup of a wall set up by hand with a grid now restarts the wall
- The players are asked together, so a few that do not answer no longer delay the others
- The API key is no longer sent on if the console redirects the request elsewhere
- A backup with no date or version no longer causes an error

## 0.3.8
- When three or more cameras stall together, one line in the drop log says which, how many tiles still play, and whether the UniFi console answers the Pi

## 0.3.7
- Backup and restore: save the settings to a file and put them back, on this Pi or a new one (step 5 on the page, or pi-view backup and pi-view restore)
- A camera that was offline when the cameras were found no longer stops the wall from starting: its tile stays empty
- Fixed a hang when a player closed its control socket without answering
- The Pi restarts after a decoder crash even when a debug bundle cannot be made, and bundles now hide more (an address at the end of a sentence, the console's name, the user name, a MAC without colons, the serial number)
- The setup screen cannot keep covering the wall, wrong pairing codes cost a longer wait each time, and the page lets go of idle connections
- A new API key is saved only after UniFi Protect accepts it, and only together with its address
- Big player logs are emptied by restarting that player, and the other logs are cut down when they grow large

## 0.3.6
- An icon (a camera lens on a TV) in the browser tab and beside the page title, and the title links to the project on GitHub

## 0.3.5
- Debug bundle downloads take the file name from the list of saved bundles, which closes two code scanning alerts (it was not exploitable)

## 0.3.4
- Saved layouts: give the wall's arrangement a name, then switch back to it with one click
- A saved layout keeps the shape, the camera in each tile, and Fill or Fit
- `pi-view layouts` and `pi-view layout NAME` do the same from a shell

## 0.3.3
- If the Pi's video decoder crashes and the wall stays down, the Pi saves a debug bundle and restarts itself
- Debug bundles for asking for help: logs and tile states with addresses and keys removed, and each camera labelled
- A "Problems and debug" section on the page, and a notice after the Pi restarted itself
- One `pi-view` command for everything in a shell, with help for each command
- `pi-view check` looks for a new release without installing it
- A TV schedule option to stop the cameras while the TV is off (off unless you tick it)
- Run install.sh again to let the Pi restart itself (it adds one rule, for that one command)

## 0.3.2
- A notice after an upgrade or rollback, with what changed and a Reload button
- A "Check for updates" button, and the reason when a check fails
- Restarting the wall closes the cameras one at a time, to avoid a crash in the Pi's video decoder
- The TV schedule shows the Pi's time zone and time

## 0.3.1
- Choose Fill or Fit for cameras that are not 16:9, such as 4:3 doorbells
- Pair, list and unpair browsers over SSH with web.py
- The page looks for new releases every 5 minutes

## 0.3.0
- Set up and watch the wall from a web page, paired by a code on the TV
