module github.com/krypton-byte/neonize

go 1.26.0

require (
	github.com/lib/pq v1.12.3
	github.com/mattn/go-sqlite3 v1.14.55
	github.com/purpshell/meowcaller v0.0.0-20261208073839-59cb69003f2b
	github.com/rs/zerolog v1.35.1
	go.mau.fi/util v0.12.0
	go.mau.fi/whatsmeow v0.0.0-20261216173742-6986d8707c02
	google.golang.org/protobuf v1.36.12
)

require (
	filippo.io/edwards25519 v1.2.0 // indirect
	github.com/beeper/argo-go v1.1.2 // indirect
	github.com/coder/websocket v1.8.16 // indirect
	github.com/elliotchance/orderedmap/v3 v3.3.0 // indirect
	github.com/google/uuid v1.6.0 // indirect
	github.com/hajimehoshi/go-mp3 v0.3.4 // indirect
	github.com/mattn/go-colorable v0.1.16 // indirect
	github.com/mattn/go-isatty v0.0.24 // indirect
	github.com/petermattis/goid v0.0.0-20261216155153-175c39f47129 // indirect
	github.com/pion/datachannel v1.6.4 // indirect
	github.com/pion/dtls/v3 v3.1.16 // indirect
	github.com/pion/logging v0.2.4 // indirect
	github.com/pion/opus v0.2.0 // indirect
	github.com/pion/randutil v0.1.0 // indirect
	github.com/pion/sctp v1.12.3 // indirect
	github.com/pion/transport/v5 v5.1.7 // indirect
	github.com/vektah/gqlparser/v2 v2.5.66 // indirect
	go.mau.fi/libsignal v0.2.3 // indirect
	golang.org/x/crypto v0.62.0 // indirect
	golang.org/x/exp v0.0.0-20261216152054-b7a3c825e62f // indirect
	golang.org/x/net v0.65.0 // indirect
	golang.org/x/sync v0.25.0 // indirect
	golang.org/x/sys v0.51.0 // indirect
	golang.org/x/text v0.45.0 // indirect
)

// meowcaller after 6d9b7b2c builds on the hypermeow fork of whatsmeow, whose
// types don't match go.mau.fi/whatsmeow. Pin it so `go get -u` (autobump)
// can't move it.
replace github.com/purpshell/meowcaller => github.com/purpshell/meowcaller v0.0.0-20260726180203-6d9b7b2c1807
