# Browser zone selection plan

Status: draft

## Goal

Allow a user to draw the motion-detection zone directly on the live camera image in the browser. The user should not need to calculate normalized coordinates manually.

The selected zone controls motion analysis only. Saved clips continue to contain the complete camera frame.

## Scope of this change

- RTSP and HTTP(S) MJPEG camera profiles in the browser control panel.
- A draggable rectangle over the live preview.
- Conversion from displayed pixels to normalized `left, top, right, bottom` values.
- Synchronization with the existing zone fields and profile save flow.
- A Full frame action.
- Validation and responsive behavior when the browser window changes size.

## Implementation

1. Keep `launch.py` as the supported entry point. It bootstraps the virtual environment and invokes `control.py --web`.
2. Keep browser presentation and pointer handling in `web_control.py`, where the live `/preview.mjpg` image is already rendered.
3. Wrap the image in a positioned selection surface and draw the current zone as an overlay.
4. Use pointer events and the displayed image bounding rectangle so mouse, touch, responsive resizing, and different camera aspect ratios map to the same normalized coordinates.
5. Update the existing `zone_left`, `zone_top`, `zone_right`, and `zone_bottom` fields after a valid drag. Manual edits continue to redraw the overlay.
6. Submit the existing `/save` form. `ControlManager.form_profile()` and `control.parse_zone()` remain the server-side source of validation, and a running IP-camera worker is restarted through the existing save flow.

## Native Android source

The native Android source currently supplies its preview and zone through the phone app. Its browser panel intentionally has no live image, and its worker does not consume the saved browser profile zone. Making browser selection authoritative for that source would require a separate authenticated receiver control endpoint, a preview proxy or persisted receiver preview, and synchronization of the effective zone back to the phone. That is a follow-up phase rather than silently changing the existing phone workflow.

## Verification

- Render the browser dashboard for IP-camera and native-Android profiles and verify the correct selector/help text is shown.
- Verify drag selection in all four drag directions and on a narrow/mobile layout.
- Verify manual coordinate edits, Full frame, invalid/small drags, and save/restart behavior.
- Run Python compilation and the existing unit tests.
- Manually confirm that a selected right-half zone is stored as approximately `0.5,0,1,1` and that exported clips remain uncropped.

## Acceptance criteria

- A user can start an RTSP/MJPEG profile, see the live image, drag a rectangle, and see the rectangle remain over the image.
- The four zone fields reflect the rectangle without manual calculation.
- Saving and restarting preserves the selected zone.
- The detector uses the selected zone while exported video remains full-frame.
- `python3.12 launch.py` remains the documented way to start the browser panel.
