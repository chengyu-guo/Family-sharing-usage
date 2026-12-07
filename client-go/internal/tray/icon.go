package tray

import (
	"encoding/binary"
	"math"
)

// BuildTrayICO generates a 16x16 32-bit BGRA Windows ICO icon in memory.
func BuildTrayICO() []byte {
	return BuildICO(16)
}

// BuildWindowICO generates a crisp 32x32 32-bit BGRA Windows ICO icon for the window chrome and taskbar.
func BuildWindowICO() []byte {
	return BuildICO(32)
}

// BuildICO renders an anti-aliased indigo-cyan orbital emblem ICO without external assets.
func BuildICO(size int) []byte {
	if size <= 0 {
		size = 32
	}
	w, h := size, size
	pixelBytes := w * h * 4
	andMaskBytes := ((w + 31) / 32) * 4 * h
	bmpHeaderSize := 40
	imageSize := bmpHeaderSize + pixelBytes + andMaskBytes

	buf := make([]byte, 6+16+imageSize)
	// ICONDIR
	binary.LittleEndian.PutUint16(buf[0:2], 0)
	binary.LittleEndian.PutUint16(buf[2:4], 1)
	binary.LittleEndian.PutUint16(buf[4:6], 1)
	// ICONDIRENTRY
	if w < 256 {
		buf[6] = byte(w)
	}
	if h < 256 {
		buf[7] = byte(h)
	}
	binary.LittleEndian.PutUint16(buf[10:12], 1)
	binary.LittleEndian.PutUint16(buf[12:14], 32)
	binary.LittleEndian.PutUint32(buf[14:18], uint32(imageSize))
	binary.LittleEndian.PutUint32(buf[18:22], 22)

	// BITMAPINFOHEADER (bottom-up 32bpp, height = 2*h for XOR+AND)
	off := 22
	binary.LittleEndian.PutUint32(buf[off+0:off+4], 40)
	binary.LittleEndian.PutUint32(buf[off+4:off+8], uint32(w))
	binary.LittleEndian.PutUint32(buf[off+8:off+12], uint32(h*2))
	binary.LittleEndian.PutUint16(buf[off+12:off+14], 1)
	binary.LittleEndian.PutUint16(buf[off+14:off+16], 32)
	binary.LittleEndian.PutUint32(buf[off+20:off+24], uint32(pixelBytes+andMaskBytes))

	pixOff := off + bmpHeaderSize
	half := (float64(w) - 1) / 2.0
	outerR := float64(w) * 0.46
	ringInner := float64(w) * 0.25
	ringOuter := float64(w) * 0.34
	coreR := float64(w) * 0.14

	for y := 0; y < h; y++ {
		for x := 0; x < w; x++ {
			dx := float64(x) - half
			dy := float64(y) - half
			dist := math.Hypot(dx, dy)
			t := (float64(x) + float64(y)) / float64(2*w)

			// Base indigo (#6366f1) -> cyan (#0ea5e9) gradient
			r := 99.0*(1-t) + 14.0*t
			g := 102.0*(1-t) + 165.0*t
			b := 241.0*(1-t) + 233.0*t

			alpha := clamp01(outerR + 0.6 - dist)
			if alpha <= 0 {
				continue
			}

			// White orbital arc (break on top-right quadrant) + center dot
			angle := math.Atan2(dy, dx) // -pi..pi
			inGap := angle > -0.95 && angle < -0.15
			onRing := 0.0
			if !inGap {
				onRing = clamp01(dist-ringInner+0.5) * clamp01(ringOuter+0.5-dist)
			}
			onCore := clamp01(coreR + 0.5 - dist)
			whiteMix := math.Max(onRing*0.92, onCore)

			r = r*(1-whiteMix) + 248.0*whiteMix
			g = g*(1-whiteMix) + 250.0*whiteMix
			b = b*(1-whiteMix) + 252.0*whiteMix

			row := h - 1 - y
			p := pixOff + (row*w+x)*4
			buf[p+0] = byte(math.Round(b))
			buf[p+1] = byte(math.Round(g))
			buf[p+2] = byte(math.Round(r))
			buf[p+3] = byte(math.Round(alpha * 255))
		}
	}
	return buf
}

func clamp01(v float64) float64 {
	if v <= 0 {
		return 0
	}
	if v >= 1 {
		return 1
	}
	return v
}
