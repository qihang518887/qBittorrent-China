package main

import (
	"bufio"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"net"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

type logger struct {
	mu  sync.Mutex
	enc *json.Encoder
	f   *os.File
}

func openLogger(path string) (*logger, error) {
	if path == "" {
		return &logger{}, nil
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0644)
	if err != nil {
		return nil, err
	}
	return &logger{enc: json.NewEncoder(f), f: f}, nil
}

func (l *logger) log(ev string, fields map[string]any) {
	if l == nil || l.enc == nil {
		return
	}
	m := map[string]any{"ts": time.Now().Format("2006-01-02T15:04:05.000Z07:00"), "ev": ev}
	for k, v := range fields {
		m[k] = v
	}
	l.mu.Lock()
	_ = l.enc.Encode(m)
	l.mu.Unlock()
}

func (l *logger) close() {
	if l != nil && l.f != nil {
		_ = l.f.Close()
	}
}

func makeReuse(reusePort bool) func(string, string, syscall.RawConn) error {
	return func(network, address string, c syscall.RawConn) error {
		var ctrlErr error
		err := c.Control(func(fd uintptr) {
			if e := syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, syscall.SO_REUSEADDR, 1); e != nil {
				ctrlErr = e
				return
			}
			if reusePort {
				const soReusePort = 15 // Linux asm-generic/socket.h SO_REUSEPORT
				ctrlErr = syscall.SetsockoptInt(int(fd), syscall.SOL_SOCKET, soReusePort, 1)
			}
		})
		if err != nil {
			return err
		}
		return ctrlErr
	}
}

func writePid(path string) {
	if path != "" {
		_ = os.WriteFile(path, []byte(fmt.Sprint(os.Getpid())), 0644)
	}
}

func cmdServe(args []string) {
	fs := flag.NewFlagSet("serve", flag.ExitOnError)
	addr := fs.String("addr", ":9000", "listen address")
	logPath := fs.String("log", "", "JSONL event log path")
	pidPath := fs.String("pidfile", "", "pid file path")
	ttl := fs.Int("ttl", 900, "seconds before server exits")
	reusePort := fs.Bool("reuseport", false, "enable SO_REUSEPORT on listener")
	_ = fs.Parse(args)

	lg, err := openLogger(*logPath)
	if err != nil {
		fatalJSON("serve_open_log_failed", err)
	}
	defer lg.close()
	writePid(*pidPath)

	lc := net.ListenConfig{Control: makeReuse(*reusePort)}
	ln, err := lc.Listen(context.Background(), "tcp", *addr)
	if err != nil {
		lg.log("listen_error", map[string]any{"addr": *addr, "error": err.Error()})
		fatalJSON("listen_failed", err)
	}
	defer ln.Close()
	lg.log("listening", map[string]any{"addr": ln.Addr().String()})

	var seq atomic.Int64
	done := make(chan struct{})
	go func() {
		select {
		case <-time.After(time.Duration(*ttl) * time.Second):
			_ = ln.Close()
		case <-done:
		}
	}()

	for {
		conn, err := ln.Accept()
		if err != nil {
			select {
			case <-done:
			default:
				close(done)
			}
			lg.log("server_exit", map[string]any{"addr": *addr})
			return
		}
		id := seq.Add(1)
		go handleConn(conn, id, lg)
	}
}

func handleConn(conn net.Conn, id int64, lg *logger) {
	defer func() {
		_ = conn.Close()
		lg.log("close", map[string]any{"id": id, "local": conn.LocalAddr().String(), "remote": conn.RemoteAddr().String()})
	}()
	lg.log("accept", map[string]any{"id": id, "local": conn.LocalAddr().String(), "remote": conn.RemoteAddr().String()})
	br := bufio.NewReader(conn)
	for {
		_ = conn.SetDeadline(time.Now().Add(600 * time.Second))
		line, err := br.ReadString('\n')
		line = strings.TrimRight(line, "\r\n")
		if len(line) > 0 {
			lg.log("data", map[string]any{"id": id, "local": conn.LocalAddr().String(), "remote": conn.RemoteAddr().String(), "line": line})
			reply := fmt.Sprintf("ACK|%d|%s|%s|%s\n", id, conn.LocalAddr().String(), conn.RemoteAddr().String(), line)
			if _, werr := conn.Write([]byte(reply)); werr != nil {
				return
			}
		}
		if err != nil {
			return
		}
	}
}

func cmdDial(args []string) {
	fs := flag.NewFlagSet("dial", flag.ExitOnError)
	local := fs.String("local", "0.0.0.0:0", "local bind address")
	remote := fs.String("remote", "", "remote address host:port")
	send := fs.String("send", "hello", "base message to send; empty disables payload")
	hold := fs.Float64("hold", 0, "seconds to keep connection open after initial exchange")
	interval := fs.Float64("interval", 0, "seconds between periodic exchanges during hold (0 = hold silently)")
	timeout := fs.Float64("timeout", 4, "connect timeout seconds")
	ioTimeout := fs.Float64("iotimeout", 4, "read/write timeout seconds")
	logPath := fs.String("log", "", "JSONL event log path")
	pidPath := fs.String("pidfile", "", "pid file path")
	_ = fs.Parse(args)

	lg, err := openLogger(*logPath)
	if err != nil {
		fatalJSON("dial_open_log_failed", err)
	}
	defer lg.close()
	writePid(*pidPath)

	start := time.Now()
	laddr, err := net.ResolveTCPAddr("tcp", *local)
	if err != nil {
		fatalJSON("bad_local_addr", err)
	}
	d := net.Dialer{Timeout: time.Duration(*timeout * float64(time.Second)), Control: makeReuse(true), LocalAddr: laddr}
	conn, err := d.Dial("tcp", *remote)
	summary := map[string]any{"ok": false, "requestedLocal": *local, "exchanges": 0}
	if err != nil {
		summary["error"] = err.Error()
		lg.log("summary", summary)
		_ = json.NewEncoder(os.Stdout).Encode(summary)
		return
	}
	// 如指定了非 :0 的本地绑定地址，Dialer.LocalAddr 生效；否则用真实 socket 本地地址
	summary["local"] = conn.LocalAddr().String()
	summary["remote"] = conn.RemoteAddr().String()
	lg.log("open", map[string]any{"local": conn.LocalAddr().String(), "remote": conn.RemoteAddr().String()})
	defer func() {
		_ = conn.Close()
		summary["durationMs"] = time.Since(start).Milliseconds()
		lg.log("summary", summary)
		_ = json.NewEncoder(os.Stdout).Encode(summary)
	}()

	br := bufio.NewReader(conn)
	exchange := func(line string) bool {
		_ = conn.SetDeadline(time.Now().Add(time.Duration(*ioTimeout * float64(time.Second))))
		if _, err := conn.Write([]byte(line + "\n")); err != nil {
			lg.log("write_error", map[string]any{"error": err.Error(), "line": line})
			summary["lastError"] = err.Error()
			return false
		}
		reply, err := br.ReadString('\n')
		reply = strings.TrimRight(reply, "\r\n")
		if err != nil {
			lg.log("read_error", map[string]any{"error": err.Error(), "line": line})
			summary["lastError"] = err.Error()
			return false
		}
		lg.log("reply", map[string]any{"line": line, "reply": reply, "local": conn.LocalAddr().String(), "remote": conn.RemoteAddr().String(), "elapsedSec": time.Since(start).Seconds()})
		summary["lastReply"] = reply
		summary["exchanges"] = summary["exchanges"].(int) + 1
		return true
	}

	if *send != "" {
		if !exchange(fmt.Sprintf("%s-0", *send)) {
			summary["ok"] = false
			return
		}
		summary["ok"] = true
	} else {
		summary["ok"] = true
	}

	if *hold > 0 {
		deadline := time.Duration(*hold * float64(time.Second))
		if *interval > 0 && *send != "" {
			step := time.Duration(*interval * float64(time.Second))
			for tick := 1; ; tick++ {
				at := time.Duration(tick) * step
				if at > deadline {
					break
				}
				wait := at - time.Since(start)
				if wait > 0 {
					time.Sleep(wait)
				}
				if !exchange(fmt.Sprintf("%s-%d", *send, tick)) {
					return
				}
			}
			if rem := deadline - time.Since(start); rem > 0 {
				time.Sleep(rem)
			}
		} else {
			time.Sleep(deadline)
		}
	}
}

func fatalJSON(msg string, err error) {
	b, _ := json.Marshal(map[string]any{"ok": false, "fatal": msg, "error": err.Error()})
	_, _ = os.Stdout.Write(append(b, '\n'))
	os.Exit(1)
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: labtcp serve|dial [flags]")
		os.Exit(2)
	}
	switch os.Args[1] {
	case "serve":
		cmdServe(os.Args[2:])
	case "dial":
		cmdDial(os.Args[2:])
	default:
		fmt.Fprintln(os.Stderr, "unknown subcommand: "+os.Args[1])
		os.Exit(2)
	}
}
