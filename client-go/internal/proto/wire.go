package proto

// Wire-format protobuf decoder in pure Go (zero external proto dependencies).
// Designed strictly for numeric metadata / model enum extraction; malformed
// inputs fail gracefully without panicking.

const (
	WireVarint          = 0
	WireFixed64         = 1
	WireLengthDelimited = 2
	WireFixed32         = 5
)

type Field struct {
	Number int
	Wire   int
	Varint uint64
	Bytes  []byte
}

func DecodeFields(data []byte) []Field {
	var fields []Field
	i := 0
	n := len(data)
	for i < n {
		tag, next := readVarint(data, i)
		if next < 0 {
			break
		}
		i = next
		fieldNum := int(tag >> 3)
		wireType := int(tag & 0x07)
		if fieldNum <= 0 {
			break
		}
		switch wireType {
		case WireVarint:
			val, next := readVarint(data, i)
			if next < 0 {
				return fields
			}
			i = next
			fields = append(fields, Field{Number: fieldNum, Wire: wireType, Varint: val})
		case WireFixed64:
			if i+8 > n {
				return fields
			}
			fields = append(fields, Field{Number: fieldNum, Wire: wireType, Bytes: data[i : i+8]})
			i += 8
		case WireLengthDelimited:
			length, next := readVarint(data, i)
			if next < 0 {
				return fields
			}
			i = next
			l := int(length)
			if l < 0 || i+l > n {
				return fields
			}
			fields = append(fields, Field{Number: fieldNum, Wire: wireType, Bytes: data[i : i+l]})
			i += l
		case WireFixed32:
			if i+4 > n {
				return fields
			}
			fields = append(fields, Field{Number: fieldNum, Wire: wireType, Bytes: data[i : i+4]})
			i += 4
		default:
			// Unsupported deprecated group wire types -> stop parsing this message safely
			return fields
		}
	}
	return fields
}

func readVarint(data []byte, pos int) (uint64, int) {
	var val uint64
	var shift uint
	n := len(data)
	for pos < n && shift < 64 {
		b := data[pos]
		pos++
		val |= uint64(b&0x7f) << shift
		if (b & 0x80) == 0 {
			return val, pos
		}
		shift += 7
	}
	return 0, -1
}

// ParseTimestamp extracts Unix seconds from a google.protobuf.Timestamp message
// (field 1 = seconds, field 2 = nanos). Returns 0 if invalid/out of range.
func ParseTimestamp(data []byte) int64 {
	var secs int64
	for _, f := range DecodeFields(data) {
		if f.Number == 1 && f.Wire == WireVarint {
			secs = int64(f.Varint)
			break
		}
	}
	// Sanity range: 2020-01-01 to 2100-01-01
	if secs >= 1577836800 && secs <= 4102444800 {
		return secs
	}
	return 0
}
