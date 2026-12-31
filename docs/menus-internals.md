# How Rift delivers menus

The public APIs are [inventory menus](menus.md) and [dialogs](dialogs.md).
Their implementation lives in `src/presentation`.

## Session ownership

The script task validates a definition, resolves text for the client and
encodes the packets into a temporary screen. Only a complete candidate
can replace the current one. The player task writes the packets with its
usual framing, compression and encryption. An invalid patch leaves the
previous screen and its callbacks available.

Each session can have one open screen. Rift allocates its storage on demand
and releases it when the screen closes. A screen can hold up to 2 MiB of
framed packets and 256 KiB of callback data. Menus also retain the JSON
definition for patches, up to 256 KiB. Notifications contain the submitting
session's identity, the owner and the event data. No Lua handles cross tasks
or survive a callback. The queue holds 128 ordinary notifications of up to
24 KiB each. When it fills, Rift drops new ordinary notifications and keeps
space for close events from all open menus.

## Inventory windows

Rift rotates window IDs from 101 through 127. Older clients use a byte
for the ID and newer clients use a VarInt. An ID in this range occupies a
single byte either way. After a close, Rift consumes late packets for the
retired ID until it or the backend reuses the number. From 1.17.1 onward,
the state ID also distinguishes updates to the same window.

Opening a menu supplies the upper slots and an empty cursor. Subsequent
updates send changed slots. A title change sends the open packet with the
same window ID and refreshes the full contents. A change to an action,
allowed clicks, close behavior, payload or shared state advances the
affected button's earliest valid state. Cosmetic changes preserve it.
At state 32767 the next update rotates the window ID to avoid ambiguity.

Client prediction can briefly show a button item on the cursor. The proxy consumes
the click, validates the position, state and click kind, and looks up the
action and payload in its own table. Clicks never give the backend any
claimed button stack. For 1.20.5 through 1.21.4, an unknown component
patch is ignored and requests an inventory refresh. Since 1.21.5, click
packets carry component hashes. Anvil redraws skip the left input to avoid
resetting the field while the player types.

## Inventory refresh

A client on 1.12 through 1.16.5 numbers each inventory transaction. Rift
echoes that number and rejects the predicted item move before it closes or
redraws the menu. The button action still runs. Rift consumes the client's
confirmation even when the menu has already closed.

A click that can affect the real inventory rows may cause the client to
predict a move. Rift asks the backend to resend its authoritative inventory
at most once every 250 ms. Its request names the player's inventory and
slot -1, the space between cells.

| Version | Refresh request |
| --- | --- |
| 1.12 through 1.16.5 | A transaction with an impossible result of 99 stone. Rift acknowledges the rejected transaction |
| 1.17 | A deliberately mismatched prediction for all 46 inventory slots |
| 1.17.1 and later | An out-of-date state ID of -1 with no changed slots |

## Data and verification

`src/presentation/catalog` stores item names and release-specific registry
orders as shared spans, plus ID and damage pairs for 1.12. The data comes
from the vanilla server reports and PrismarineJS minecraft-data at
`9b995542ab4a17837dee785439954e43d031b33e`. Packet order follows vanilla
packet reports and the older ViaVersion packet enums at
`22ea5afea51b01ec3e1d3f6d94cdf173d3dd3947`.

Run `python3 tests/presentation_gyr.py --binary ./rift` against a built
proxy. The test speaks the protocol to both sides of Rift using local TCP
connections. It exercises all supported wire versions, including menu
updates, stale clicks, anvil input, dialog responses, localized text,
boss bars and cross-server tab entries. Add `--protocol 771` to focus the
version sweep on one release.
