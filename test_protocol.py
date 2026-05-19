"""
Verify that our Python serialization matches the scrcpy C test vectors exactly.
"""
import struct
import sys

# Import from our client
sys.path.insert(0, ".")
from scrcpy_client import (
    serialize_touch_event,
    float_to_u16fp,
    SC_CONTROL_MSG_TYPE_INJECT_TOUCH_EVENT,
    AMOTION_EVENT_ACTION_DOWN,
    AMOTION_EVENT_BUTTON_PRIMARY,
)


def test_touch_event_serialization():
    """
    From test_control_msg_serialize.c::test_serialize_inject_touch_event:

    action = AMOTION_EVENT_ACTION_DOWN (0)
    pointer_id = 0x1234567887654321
    x=100, y=200, screen_width=1080, screen_height=1920
    pressure = 1.0
    action_button = AMOTION_EVENT_BUTTON_PRIMARY (1)
    buttons = AMOTION_EVENT_BUTTON_PRIMARY (1)

    Expected (32 bytes):
        0x02,                                              // type
        0x00,                                              // action DOWN
        0x12, 0x34, 0x56, 0x78, 0x87, 0x65, 0x43, 0x21,  // pointer id
        0x00, 0x00, 0x00, 0x64,                            // x = 100
        0x00, 0x00, 0x00, 0xc8,                            // y = 200
        0x04, 0x38,                                        // width = 1080
        0x07, 0x80,                                        // height = 1920
        0xff, 0xff,                                        // pressure = 1.0
        0x00, 0x00, 0x00, 0x01,                            // action_button
        0x00, 0x00, 0x00, 0x01,                            // buttons
    """
    expected = bytes([
        0x02,                                              # type
        0x00,                                              # action DOWN
        0x12, 0x34, 0x56, 0x78, 0x87, 0x65, 0x43, 0x21,  # pointer id
        0x00, 0x00, 0x00, 0x64,                            # x = 100
        0x00, 0x00, 0x00, 0xc8,                            # y = 200
        0x04, 0x38,                                        # width = 1080
        0x07, 0x80,                                        # height = 1920
        0xff, 0xff,                                        # pressure = 1.0
        0x00, 0x00, 0x00, 0x01,                            # action_button
        0x00, 0x00, 0x00, 0x01,                            # buttons
    ])

    result = serialize_touch_event(
        action=AMOTION_EVENT_ACTION_DOWN,
        x=100, y=200,
        screen_width=1080, screen_height=1920,
        pointer_id=0x1234567887654321,
        pressure=1.0,
        action_button=AMOTION_EVENT_BUTTON_PRIMARY,
        buttons=AMOTION_EVENT_BUTTON_PRIMARY,
    )

    print(f"Expected length: {len(expected)}")
    print(f"Result   length: {len(result)}")
    assert len(result) == 32, f"Expected 32 bytes, got {len(result)}"

    print(f"\nExpected: {expected.hex(' ')}")
    print(f"Result:   {result.hex(' ')}")

    if result == expected:
        print("\n[PASS] PASS: Touch event serialization matches scrcpy test vector exactly!")
    else:
        print("\n[FAIL] FAIL: Mismatch detected!")
        for i in range(len(expected)):
            if result[i] != expected[i]:
                print(f"  Byte {i}: expected 0x{expected[i]:02x}, got 0x{result[i]:02x}")
        sys.exit(1)


def test_float_to_u16fp():
    """Verify float-to-fixed-point conversion."""
    assert float_to_u16fp(0.0) == 0
    assert float_to_u16fp(1.0) == 0xFFFF
    assert float_to_u16fp(0.5) == 0x7FFF  # approximately
    print("[PASS] PASS: float_to_u16fp conversion correct!")


if __name__ == "__main__":
    test_float_to_u16fp()
    test_touch_event_serialization()
    print("\nAll tests passed!")
