// Standalone endpoints for the offline Docker lab. No host sockets or external modules.
package main

import (
	"bytes"
	"encoding/binary"
	"encoding/hex"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	hash     = "qbt-lab-info-hash-01"
	clientID = "-LABC01-123456789012"
	peerID   = "-LABP01-123456789012"
	tracker  = "http://10.210.0.3:8080/announce"
	bind     = "10.100.0.2:18080"
)

var be = binary.BigEndian

func must(err error) {
	if err != nil {
		panic(err)
	}
}
func check(ok bool) {
	if !ok {
		panic("invalid lab message")
	}
}
func addr(s string) *net.TCPAddr    { a, e := net.ResolveTCPAddr("tcp4", s); must(e); return a }
func compact(a *net.TCPAddr) []byte { return be.AppendUint16(bytes.Clone(a.IP.To4()), uint16(a.Port)) }
func dial(dst string) net.Conn {
	d := net.Dialer{LocalAddr: addr(bind), Timeout: 3 * time.Second}
	c, e := d.Dial("tcp4", dst)
	must(e)
	check(c.LocalAddr().String() == bind)
	return c
}
func exchange(c net.Conn, msg []byte, size int) []byte {
	must(c.SetDeadline(time.Now().Add(3 * time.Second)))
	_, e := c.Write(msg)
	must(e)
	b := make([]byte, size)
	_, e = io.ReadFull(c, b)
	must(e)
	return b
}
func handshake(id string) []byte {
	return []byte("\x13BitTorrent protocol" + strings.Repeat("\x00", 8) + hash + id)
}
func serve(endpoint string, handler func(net.Conn)) {
	l, e := net.Listen("tcp4", endpoint)
	must(e)
	defer l.Close()
	fmt.Println("ready", endpoint)
	for {
		c, e := l.Accept()
		must(e)
		go func() { defer c.Close(); must(c.SetDeadline(time.Now().Add(4 * time.Second))); handler(c) }()
	}
}
func stun(c net.Conn) {
	var h [20]byte
	if _, e := io.ReadFull(c, h[:]); e != nil || be.Uint32(h[:4]) != 0x00010000 || be.Uint32(h[4:8]) != 0x2112a442 {
		return
	}
	a := c.RemoteAddr().(*net.TCPAddr)
	fmt.Println("STUN", a)
	be.PutUint32(h[:4], 0x0101000c)
	msg := append(h[:], 0, 0x20, 0, 8, 0, 1)
	msg = be.AppendUint16(msg, uint16(a.Port)^0x2112)
	msg = be.AppendUint32(msg, be.Uint32(a.IP.To4())^0x2112a442)
	_, _ = c.Write(msg)
}
func beat(c net.Conn) {
	b := make([]byte, 1)
	if _, e := io.ReadFull(c, b); e == nil {
		fmt.Println("keep", c.RemoteAddr())
		_, _ = c.Write(compact(c.RemoteAddr().(*net.TCPAddr)))
	}
}
func short(dst string, msg []byte, size int) []byte {
	c := dial(dst)
	defer c.Close()
	b := exchange(c, msg, size)
	// Require remote FIN before releasing the exclusive local port.
	_, err := c.Read(make([]byte, 1))
	check(err == io.EOF)
	return b
}
func listenBT(c net.Conn) {
	b := make([]byte, 68)
	if _, e := io.ReadFull(c, b); e != nil || !bytes.Equal(b, handshake(peerID)) {
		return
	}
	fmt.Println("BT", c.RemoteAddr(), c.LocalAddr())
	_, _ = c.Write(handshake(clientID))
	// Test-only bilateral BEP 3 keep-alive frames on this exact inbound flow.
	var frame [4]byte
	for {
		_ = c.SetDeadline(time.Now().Add(12 * time.Second))
		if _, err := io.ReadFull(c, frame[:]); err != nil || be.Uint32(frame[:]) != 0 {
			return
		}
		if _, err := c.Write(frame[:]); err != nil {
			return
		}
		fmt.Println("active", c.RemoteAddr(), c.LocalAddr())
	}
}
func serveTracker() {
	var mu sync.Mutex
	var entry []byte
	http.HandleFunc("/announce", func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		p, err := strconv.Atoi(q.Get("port"))
		a := addr(r.RemoteAddr)
		if err != nil || p < 1 || p > 65535 || q.Get("info_hash") != hash || q.Get("compact") != "1" {
			http.Error(w, "invalid", 400)
			return
		}
		mu.Lock()
		defer mu.Unlock()
		switch q.Get("peer_id") {
		case clientID:
			if a.IP.String() != "10.210.0.1" {
				http.Error(w, "wrong path", 403)
				return
			}
			a.Port = p
			entry = compact(a)
			if q.Get("event") == "stopped" {
				entry = nil
			}
			fmt.Println("announce", a, q.Get("event"))
		case peerID:
			if a.IP.String() != "10.210.0.4" {
				http.Error(w, "wrong peer", 403)
				return
			}
		default:
			http.Error(w, "unknown", 400)
			return
		}
		fmt.Fprintf(w, "d8:intervali60e5:peers%d:%se", len(entry), entry)
	})
	must(http.ListenAndServe("10.210.0.3:8080", nil))
}
func announce(id, port, event string) []byte {
	q := url.Values{"info_hash": {hash}, "peer_id": {id}, "port": {port}, "compact": {"1"}, "uploaded": {"0"}, "downloaded": {"0"}, "left": {"1"}, "event": {event}}
	h := http.Client{Timeout: 4 * time.Second, Transport: &http.Transport{}}
	r, e := h.Get(tracker + "?" + q.Encode())
	must(e)
	defer r.Body.Close()
	check(r.StatusCode == 200)
	b, e := io.ReadAll(io.LimitReader(r.Body, 128))
	must(e)
	if string(b) == "d8:intervali60e5:peers0:e" {
		return nil
	}
	prefix := "d8:intervali60e5:peers6:"
	check(bytes.HasPrefix(b, []byte(prefix)) && len(b) == len(prefix)+7 && b[len(b)-1] == 'e')
	return b[len(prefix) : len(b)-1]
}
func endpoint(b []byte) string { return fmt.Sprintf("%s:%d", net.IP(b[:4]), be.Uint16(b[4:])) }
func main() {
	args := os.Args[1:]
	switch args[0] {
	case "stund":
		serve("10.210.0.2:3478", stun)
	case "tracker":
		go serve("10.210.0.3:9000", beat)
		serveTracker()
	case "listener":
		serve("10.100.0.2:50000", listenBT)
	case "probe":
		msg, e := hex.DecodeString(args[1])
		must(e)
		fmt.Printf("%x\n", short("10.210.0.2:3478", msg, 32))
	case "keep":
		n, e := strconv.Atoi(args[1])
		must(e)
		start := time.Now()
		for i := 0; i < n; i++ {
			time.Sleep(time.Until(start.Add(time.Duration(i) * 10 * time.Second)))
			fmt.Printf("%.3f %s\n", time.Since(start).Seconds(), endpoint(short("10.210.0.3:9000", []byte{'K'}, 6)))
		}
	case "announce":
		b := announce(clientID, args[1], args[2])
		if b == nil {
			fmt.Println("empty")
		} else {
			fmt.Println(endpoint(b))
		}
	case "peer", "active":
		b := announce(peerID, "6881", "started")
		if b == nil {
			fmt.Println("empty")
			return
		}
		dst := endpoint(b)
		check(net.IP(b[:4]).String() == "10.210.0.1")
		c, e := net.DialTimeout("tcp4", dst, 3*time.Second)
		if e != nil {
			fmt.Println("unreachable", dst, e)
			return
		}
		defer c.Close()
		check(bytes.Equal(exchange(c, handshake(peerID), 68), handshake(clientID)))
		fmt.Println("handshake", dst)
		if args[0] == "active" {
			for i := 0; i < 6; i++ {
				time.Sleep(4 * time.Second)
				check(be.Uint32(exchange(c, make([]byte, 4), 4)) == 0)
				fmt.Println("frame", i)
			}
		}
	default:
		panic("unknown role")
	}
}
