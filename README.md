## CS457 Game Project
This is the repo for the CS457 project. 
* docs: ai_prompts.md, sequence_diagram.md
* sprint_1: sprint_1_fsm.md, sprint_1_protocol.md
* sprint_2: sprint_2_concurrency.md
* sprint_3: Sprint_3_example.md
* sprint_4: sprint_4_dns_lookup.pcap, sprint_4_network_report.pdf, sprint_4_topology.yaml
* sprint_5: sprint_5_degraded_network.pcap, sprint_5_report.pdf
* src: client.py, server.py, questions.json
* uythoven_sow.md
* README.md

# Video walkthrough link: https://youtu.be/uCLeu_gsWEw

## Features & Architecture

* **Single-Threaded `selectors` Event Loop:** Multiplexes the listening socket, matchmaking lobby, and active game rooms on a single thread without per-client thread overhead, mutex locks, or race conditions.
* **Newline-Delimited JSON Protocol:** Exchanges UTF-8 JSON messages terminated by `\n` (`CONNECT`, `LOBBY_WAIT`, `GAME_START`, `MOVE`, `STATE_UPDATE`, `PLAYER_DISCONNECTED`, `PLAYER_RECONNECTED`, `STATE_RESUME`, `ERROR`, `DISCONNECT`, `GAME_OVER`).
* **Stateful Reconnection (60-Second Grace Period):** When a client disconnects abruptly (`transport_drop` / socket error), the server preserves the room state (scores, turn count, active player slot, and remaining shuffled question bank) in memory for 60 seconds and resumes gameplay via `STATE_RESUME` upon reconnection.
* **Dynamic Question Bank & Bonus Turns:** Loads trivia prompts from `questions.json`, deep-copies and shuffles question banks per player slot (`0` or `1`), and triggers randomized 2x point bonus turns (`200 pts`).

## Requirements

* **Python 3.8+** (uses standard library modules only—no external dependencies required):
  * `argparse`, `copy`, `json`, `random`, `selectors`, `socket`, `sys`, `time`
* **Network / Lab Environment (Optional for CML Deployment):**
  * Cisco Modeling Labs (CML) with router gateway/DNS (`server.uythoven.edu` $\rightarrow$ `192.168.20.100`), server subnet (`192.168.20.0/24`), and client subnets (`192.168.10.0/24` and `192.168.11.0/24`).
  * Wireshark / `tcpdump` for packet inspection (`sprint_5_degraded_network.pcap`).


## Setup & Execution

### 1. Clone the Repository
```bash
git clone https://github.com/Uythoven-Project/CS457-Game-Uythoven.git
cd CS457-Game-Uythoven/src
```

### 2. Configure Client Network (CML Environment)
If running inside CML client nodes (`tu-Client1` and `tu-Client2`), acquire a DHCP lease before connecting:
```bash
sudo udhcpc -i eth0
```

### 3. Start the Trivia Server
Run `server.py` on `tu-Server` (`192.168.20.100`), specifying the port, rounds, and question file:
```bash
python3 server.py -p 8080 -r 6 -q questions.json
```
*Expected output:*
```text
[+] Trivia Server listening on 0.0.0.0:8080 (Rounds: 6, Grace: 60s)...
```

### 4. Connect Two Clients
Open terminals on **Client 1** and **Client 2** and connect using the server DNS hostname (`server.uythoven.edu`) or IPv4 address (`192.168.20.100`):

**Client 1 (`tu-Client1`):**
```bash
python3 client.py -i server.uythoven.edu -p 8080 -n Player1
```

**Client 2 (`tu-Client2`):**
```bash
python3 client.py -i server.uythoven.edu -p 8080 -n Player2
```
Once both clients send `CONNECT`, the server pairs them into `room_01` and begins Turn 1.

## Command-Line Interface (CLI) Flags

### `server.py`

| Flag | Long Flag | Type | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `-p` | `--port` | `int` | `8080` | Listening port on `0.0.0.0` (`1024–65535`). |
| `-q` | `--questions` | `str` | `questions.json` | Path to the JSON trivia question bank file. |
| `-r` | `--rounds` | `int` | `10` | Total number of game turns played per match. |
| `-h` | `--help` | — | — | Show CLI help message and exit. |

### `client.py`

| Flag | Long Flag | Type | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `-i` | `--hostname` | `str` | *(Required)* | Server DNS hostname (`server.uythoven.edu`) or IPv4 address. |
| `-p` | `--port` | `int` | *(Required)* | Target server TCP port (`1024–65535`, validated at startup). |
| `-n` | `--name` | `str` | `Player1` | Player alias sent in `CONNECT` and used to reclaim a disconnected slot. |
| `-h` | `--help` | — | — | Show CLI help message and exit. |

## Testing Stateful Reconnection vs. Intentional Quit

* **Abrupt Disconnection (`transport_drop`):** Press `Ctrl+\` (`SIGQUIT`) or terminate the client terminal mid-match. Because no `DISCONNECT` JSON frame is sent before TCP EOF, the server marks the slot `TEMPORARILY_DISCONNECTED (transport_drop)` and preserves the match in memory for **60 seconds**. Re-running `client.py` with the same `-n` alias within 60 seconds triggers `STATE_RESUME` for both players.
* **Intentional Quit (`DISCONNECT`):** Pressing `Ctrl+C` (`KeyboardInterrupt`) causes `client.py` to transmit a `DISCONNECT` message (`reason: "intentional_quit"`), immediately ending the match and awarding the win to the opponent.
