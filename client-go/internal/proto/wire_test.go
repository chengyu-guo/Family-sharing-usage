package proto

import "testing"

func encodeVarint(v uint64) []byte {
	var out []byte
	for {
		b := byte(v & 0x7f)
		v >>= 7
		if v != 0 {
			b |= 0x80
		}
		out = append(out, b)
		if v == 0 {
			break
		}
	}
	return out
}

func encodeTag(fieldNum, wire int) []byte {
	return encodeVarint(uint64(fieldNum<<3 | wire))
}

func TestDecodeFieldsAndTimestamp(t *testing.T) {
	var ts []byte
	ts = append(ts, encodeTag(1, WireVarint)...)
	ts = append(ts, encodeVarint(1795700000)...)
	ts = append(ts, encodeTag(2, WireVarint)...)
	ts = append(ts, encodeVarint(12345)...)

	got := ParseTimestamp(ts)
	if got != 1795700000 {
		t.Fatalf("expected 1795700000, got %d", got)
	}

	// Corrupt/truncated buffer must never panic
	corrupt := []byte{0xff, 0xff, 0xff, 0x12, 0x7f, 0x01}
	_ = DecodeFields(corrupt)
}
