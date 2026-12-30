# Operations

**Audience:** whoever runs the box. Commands match `deploy/`; if a script and this file disagree, the
script is right, so fix this file. Elsewhere in the docs the mirror's address is written `<mirror-host>`.

**The addresses in this guide are examples.** Substitute your own wherever you see one:

| What | Example used here | Yours |
|---|---|---|
| The LAN (clients, this box, the NAS, the Proxmox host) | `192.168.1.0/24` | `LAN_CIDR` in `site.env` |
| Your router, which is also the LAN's DNS resolver | `192.168.1.1` | the resolver the container will use |
| This box (reserved in your router's DHCP server) | `192.168.1.50` | `<mirror-host>` |
| The embedding server (optional: an Ollama node or Ollama-compatible cluster for the semantic index's embedding run, [The embedding server](#the-embedding-server)) | `192.168.1.60`, port `11434` | `EMBEDDING_HOST`, `EMBEDDING_PORT` in `site.env` |
| The NFS export holding the snapshots (if you use a NAS) | `192.168.1.40:/mnt/tank/wikipedia-mirror` | your NFS export |
| The Proxmox container ID | `<ctid>` | `pct list` shows it |

Paths are inside the container unless a step says **Proxmox host**. `#` is a root prompt, `$` is any shell.

**`wiki-mirror` is the operator command** (linked at `/usr/local/bin/wiki-mirror` and `/usr/sbin/wiki-mirror`, root only; the second is
there because the shell `pct enter <ctid>` gives has no `/usr/local/bin` on its PATH). `wiki-mirror status` is the first
thing to run.

For why a stage is slow, which hardware speeds it up and what to tune first, see [PERFORMANCE.md](PERFORMANCE.md).

## The box

The reference deployment, with the example addresses above:

| | |
|---|---|
| Container | an LXC, hostname `wikipedia-mirror`, 192.168.1.50 (a DHCP reservation), Debian 12 |
| Size | 32 GB RAM (8 GB is enough for keyword search alone; with the semantic index, a monthly build was killed for memory at 16 GB on 2026-11-02, see [The monthly build](#the-monthly-build)), local NVMe disk. The maintainer's box has 6 cores (enforced since 2026-12-17) on a host it shares with other containers. |
| Snapshots | NFS dataset `192.168.1.40:/mnt/tank/wikipedia-mirror` (a NAS), mounted on the Proxmox host and bind-mounted at `/mnt/wikipedia` |
| Python | 3.13, built from source by the installer (Debian 12 ships 3.11) |
| Users | `wikimirror` (API), `wikimirror-sync` (download, parse, index), `wikimirror-media` (the reader's image fetcher), `qdrant`, `root` |
| Services | `wiki-mirror-qdrant`, `wiki-mirror` (API), `wiki-mirror-media` (the image fetcher, off until `media_contact` is set), `wiki-mirror-build` (oneshot), `wiki-mirror-maintain` (oneshot), `wiki-mirror-update` (oneshot, run by its timer), `wiki-mirror-embed` (oneshot, installed but not enabled: started by `wiki-mirror embed-now` and by `OnSuccess=` of the build unit), `wiki-mirror-pages` (oneshot, installed but not enabled: started by `wiki-mirror pages-now` and after a catch-up) |
| Timers | `wiki-mirror-build.timer` (monthly), `wiki-mirror-maintain.timer` (every 15 minutes, see [The maintenance job](#the-maintenance-job)), `wiki-mirror-update.timer` (nightly; opt-in, see [The nightly update](#the-nightly-update)) |

### Memory and disk guidance

Memory, with the box at 32 GB:

| Process | Cap | Notes |
|---|---|---|
| Qdrant | `MemoryMax=28G` (24G during a build) | The first full keyword build peaked at 5.1 GB of anonymous memory during segment merges and rests at 4.3 GB. The semantic index (W2) keeps its float16 vectors, its HNSW graph and its binary-quantized copy on disk ([D8](DECISIONS.md#d8)); measured after the rebuild, Qdrant's pinned memory rests at 7.4-7.5 GB. The cap is not that number plus headroom, because under cgroup v2 the page cache of Qdrant's memory-mapped files is charged to its cgroup: a smaller cap means a smaller cache and slower semantic search. On a 32 GB box the cap is 28G whenever no build runs, which also absorbs the 16-17 GB of anonymous memory Qdrant holds for hours after a catch-up. The build unit lowers it to 24G at runtime for its own run and puts 28G back on every stop, because 24G is what the other units' caps leave while a build runs (API 1.5G, build 5G, maintenance job 256M, about 1.25 GB for the system; [D17](DECISIONS.md#d17)). A box with less RAM lowers it by the difference. Qdrant's pinned memory during a monthly build, when two keyword indexes exist side by side, was measured on 2026-11-27 at the end of the November build, with both keyword indexes and the semantic index loaded: 13.7 GB of anonymous memory, and a cgroup peak of 16.8 GB with page cache included, under the 24G cap with no OOM kill ([D11](DECISIONS.md#d11)). The earlier 20G was sized for the index held in RAM, which needed about 22.7 GB at rest and was killed at 20G on 2026-10-23. A box that set a cap at runtime with `systemctl set-property --runtime` keeps it until reboot or the next build's stop; the unit's 28G applies after the next `install.sh` run or reboot ([below](#the-qdrant-memory-cap)). |
| API | `MemoryMax=1500M` | About 0.2 GB at rest. |
| Build | `MemoryMax=5G` | `Nice=10`, idle I/O priority: a build never makes search slow. |
| Embed | `MemoryMax=2G` | Same priorities; holds only a few windows of vectors. |
| Maintenance job | `MemoryMax=256M` | A Python process with the Qdrant client holds about 100 MB, and runs for seconds, or a minute or two when it counts or deletes. |
| Pages pass | `MemoryMax=4G` | Same priorities as the build. Holds the build lock, so never beside a build. |
| Image fetcher | `MemoryMax=512M` | One connection, one image at a time. |

`systemctl status` shows a `Memory:` line that includes reclaimable page cache. A Qdrant with its semantic index
on disk shows a large figure there on purpose: Qdrant memory-maps those files and the kernel keeps the parts in
use in spare RAM, gives them back under pressure, and a process is never OOM-killed for page cache. The cache is
lent, not owned, so the container's memory graph will read high after a semantic search and that is not a
problem. To judge Qdrant, read anonymous memory instead (`wiki-mirror status` prints it in its Maintenance
section, against the cap):

```bash
# grep '^anon ' /sys/fs/cgroup/system.slice/wiki-mirror-qdrant.service/memory.stat
```

There is deliberately no `MemoryHigh` on Qdrant: it throttled the build into timeouts on 2026-10-17.

Disk, as measured on 2026-10-18 after the move to NVMe, before the semantic index (about 100 GB more) and with one
article store: 45 GB used with compression (article store 25 GB, Qdrant 37 GB logical), 206 GB free. Up to three
article stores can be on disk while the semantic index lags a month ([D13](DECISIONS.md#d13)). A monthly build needs the new store beside the old one for a few hours, about
100 GB at peak. The build refuses to create a store or collection with fewer than `min_free_disk_gb` (20) GB
free. The merge of the semantic index's segments into 10 GB ones ([D9](DECISIONS.md#d9)) needs a further 25 GB free
for as long as it runs; the maintenance job waits for it ([below](#when-a-settings-change-waits)). The snapshot
storage holds two snapshots of about 151 GB each. Never put the store or Qdrant on network storage.

**One figure to plan with** ([SIZING.md](SIZING.md) has the arithmetic): **250 GB of fast local disk** for the
store, the index and the headroom a monthly build needs, plus **about 300 GB** of bulk storage for the two retained
snapshots. On a single disk that is about 550 GB.

**The web reader's extras come on top of that figure.** A pages file ([Article pages](#article-pages)) is about 51 GB
per snapshot (51.0 GB measured for the snapshot of 2026-12-01). It lives beside its article store in `articles/` and
is deleted with it. A monthly build keeps the previous snapshot's store, so from the second month expect two pages
files, about 100 GB (a third while the semantic index needs an older store). The image cache ([Images](#images))
takes up to `media_cache_gb` (20 GB by default).

`vm.max_map_count` (a kernel setting, changeable only on the Proxmox host) may need raising before the semantic
index (W2) is loaded: `sysctl -w vm.max_map_count=1048576` on the host.

**On ZFS, the container's dataset must cache reads** (`primarycache=all`). An LXC reads its files straight
through the host's ZFS, so with `primarycache=none` (a common pool-wide setting for VM disks, which cache in the
guest) nothing caches the mirror's reads at all: every 4 KB SQLite page or Qdrant page fetches a whole ZFS record
(128 KB by default) and throws the rest away. Measured on the maintainer's box 2026-11-28 with the dataset
inheriting `none`: reading 20,000 articles' signatures cost 1.8 GB of disk reads for 62 MB of rows (28 times), a
Qdrant scroll of 50,000 points read 2.2 GB (keyword) and 5.7 GB (semantic) from disk, and the container had read
5.5 TB in 48 hours, more than every other guest together. After `zfs set primarycache=all` on the container's
dataset alone (live, reversible with `zfs inherit primarycache <dataset>`): the Qdrant scrolls read 76 MB and
379 MB (15 to 29 times less). Article reads in page-id order improved only 1.5 times, because each one still
fetches one random 128 KB record. **On ZFS, put the article stores on a dataset of their own** with `recordsize=16K` and `primarycache=all`,
bind-mounted at `/var/lib/wiki-mirror/articles` (so every unit's sandbox paths still hold). It is the fix: the same
20,000 rows on a copy there read 234-279 MB from disk in 1.7-1.9 s (4 times the logical size, against 19 times
with the cache alone and 28 without), so a full signature pass of a store takes about 11 minutes instead of 45. A
`recordsize` applies only to files written after it is set, so move a store by copying it there (a sequential
copy of 27 GB took 2 minutes, rate-limited to 200 MB/s); each month's build then writes its new store there
directly. On an unprivileged container the dataset's directory belongs to the host's mapped ids of
`wikimirror-sync` and `wikimirror` (100000 plus the container's), mode 2750.

**Put Qdrant's storage on a dataset of its own too**, with the same properties, bind-mounted at
`/var/lib/wiki-mirror/qdrant`. Qdrant reads its memory-mapped files in 4 KB pages at random, the same mismatch. Measured
on the reference box on 2026-11-29 during a catch-up, with the same job before and after: Qdrant read 12.4 GB a minute
from the 128K dataset and 3.5-4.3 GB a minute from a 16K one, and its CPU fell from about 350% to about 160%. Move it
with Qdrant stopped (search is down meanwhile): `rsync -aHAXS --numeric-ids` of the whole directory from the
container's dataset (171 GB took 20 minutes), then compare the file count and the apparent size, then add the
bind mount and reboot the container. The directory belongs to the host's mapped id of `qdrant` (100000 plus the
container's), mode 0700. Qdrant comes up with every collection's cache cold, so the first searches are slow.

## Install

One-time provisioning, then the installer. Background: [DESIGN.md §11](DESIGN.md#11-w0-what-the-box-and-the-account-turned-out-to-be-2026-10-16).
Before you start: a dedicated x86_64 Debian 12 or 13 container or VM (the installer owns the box's firewall, so not a
shared or Docker host), the sizes in [Memory and disk guidance](#memory-and-disk-guidance), and a free Wikimedia
Enterprise account (step 3). Time: about 30 minutes to install, about 151 GB to download and about 14 hours for the
first build (measured: [The first build](#the-first-build)).

### 1. Get the installer onto the box

The installer is one script that clones the rest. It reads the site file's example from beside itself, so copy both
files first. From a checkout or a download of this repository, on your workstation:

```bash
$ scp deploy/install.sh deploy/site.env.example root@192.168.1.50:/root/
```

A container without root SSH has no `scp` route. On the **Proxmox host**, push the files in instead:

```bash
# pct push <ctid> deploy/install.sh /root/install.sh --perms 0755
# pct push <ctid> deploy/site.env.example /root/site.env.example
```

Or, in a root shell on the box (needs `curl`; read the script before you run it):

```bash
# curl -fsSLO https://raw.githubusercontent.com/SFN-ALPHA/sfn-wiki-mirror/main/deploy/install.sh
# curl -fsSLO https://raw.githubusercontent.com/SFN-ALPHA/sfn-wiki-mirror/main/deploy/site.env.example
# chmod 0755 install.sh
```

### 2. Storage at `/mnt/wikipedia`

The downloaded snapshots (about 300 GB for two) live at `/mnt/wikipedia/snapshots`. The build unit refuses to run
unless `/mnt/wikipedia` is a **mount point** ("is not a mount point"), so a plain directory is not enough. The
article store and Qdrant stay on the container's own local disk, never on network storage.

**Option A: NFS from a NAS (the reference setup).** Any NFS server will do (TrueNAS, a Linux box with `nfsd`, a
commercial NAS). An unprivileged Proxmox container cannot mount NFS, so the host mounts it and binds it in. On the
**Proxmox host**:

```bash
# mkdir -p /mnt/wikipedia-mirror
# echo '192.168.1.40:/mnt/tank/wikipedia-mirror /mnt/wikipedia-mirror nfs defaults,_netdev 0 0' >> /etc/fstab
# mount /mnt/wikipedia-mirror
# pct set <ctid> -mp1 /mnt/wikipedia-mirror,mp=/mnt/wikipedia,backup=0
# pct set <ctid> --nameserver 192.168.1.1 --searchdomain home.example     # --searchdomain is optional
# pct reboot <ctid>
```

`backup=0` keeps a Proxmox backup from including the snapshot data. The nameserver must be on the LAN: the
container's firewall allows DNS to the site's `LAN_CIDR` only ([The site file](#4-the-site-file)), and Proxmox
rewrites `resolv.conf` on every start.

**NFS user mapping.** In the unprivileged container, `wikimirror-sync` writes as UID 100000 plus its own. On the
NFS share, map every user and group to the dataset's owner (on TrueNAS, set **Mapall** user and group; other
servers call it `all_squash` with `anonuid`/`anongid`), and restrict the authorized hosts to the Proxmox host alone.
Map-all, not map-root (TrueNAS's Maproot): Maproot maps only requests that arrive as uid 0,
and none of the container's writes do. The installer creates `/mnt/wikipedia/snapshots` as `wikimirror-sync` and
writes a test file; if that test fails, this mapping is the cause.

**Option B: one local disk, no NAS.** Put the snapshots in a directory on a big local disk and bind-mount that
directory onto `/mnt/wikipedia`, so that it is a mount point. You need about 550 GB in all (250 GB local plus 300 GB
of snapshots).

* On a **VM or a privileged container or bare metal**, as root on the box:

  ```bash
  # mkdir -p /srv/wikipedia /mnt/wikipedia
  # echo '/srv/wikipedia /mnt/wikipedia none bind 0 0' >> /etc/fstab
  # mount /mnt/wikipedia
  # findmnt /mnt/wikipedia           # must print a line
  ```

* In an **unprivileged Proxmox container**, the container cannot mount anything itself, so bind the directory in
  from the **Proxmox host**. Give the directory to the container's root (host uid 100000 in the default mapping), so
  the installer can create `snapshots` inside it as `wikimirror-sync`:

  ```bash
  # mkdir -p /srv/wikipedia
  # chown 100000:100000 /srv/wikipedia
  # pct set <ctid> -mp1 /srv/wikipedia,mp=/mnt/wikipedia,backup=0
  # pct reboot <ctid>
  ```

  Inside the container, `findmnt /mnt/wikipedia` must print a line.

### 3. The Enterprise account and sign-in

Wikimedia Enterprise's **free tier** includes the Snapshot API this mirror downloads from, and needs no credit card.
Create the account at <https://enterprise.wikimedia.com/> (the free sign-up is at
`https://dashboard.enterprise.wikimedia.com/signup/`), verify your email, and note the username and password you chose. The
free tier allows 30 full-snapshot and 1,500 chunk downloads a month ([The first build](#the-first-build) shows how
the service stays within that), and a snapshot refreshes monthly.

The credentials are a username and password in a 0600 file. Type them in a root shell in the container so they never
reach a command line, a log or a repository (the username is lower-cased, as the API requires):

```bash
# install -d -m 0750 /etc/wiki-mirror
# read -r -p 'Enterprise username: ' u; read -r -s -p 'Enterprise password: ' p; echo
# ( umask 077; printf 'WME_USERNAME=%s\nWME_PASSWORD=%s\n' "${u,,}" "$p" > /etc/wiki-mirror/enterprise.env ); unset u p
```

The installer makes it `wikimirror-sync`-owned, 0600. The API user cannot read it. To change the password later, write
the file again the same way. This file exists only on the box.

### 4. The site file

One value differs from every network to the next, and the firewall is built from it, so it is yours to set. It
lives in `/etc/wiki-mirror/site.env` (root:root 0644; no secret belongs in it), never in the repository:

| Key | Required | What it is | Example |
|---|---|---|---|
| `LAN_CIDR` | yes | The IPv4 network your clients and this box share. SSH and the API port are admitted from it, and DNS, NTP and ping go to it. It must be a private network (see below), this box must have an address inside it, and the resolver in `/etc/resolv.conf` must be inside it. | `192.168.1.0/24` |
| `EMBEDDING_HOST` | no | IPv4 address of the embedding server, for the semantic index's embedding run and for the API's `semantic` and `hybrid` searches: an Ollama node, or the front end of an Ollama-compatible cluster ([The embedding server](#the-embedding-server)). It opens two egress rules, each for this one address and port: the only LAN host the build user (`wikimirror-sync`) may open a connection to, and the only connection of any kind the API user (`wikimirror`) may open ([Turning on semantic and hybrid search](#turning-on-semantic-and-hybrid-search)). Leave it out if you will not run the embedding or those searches, or if Ollama runs on this box (loopback is already admitted to every user but the image fetcher). | `192.168.1.60` |
| `EMBEDDING_PORT` | no | That server's TCP port (Ollama's own is 11434). Give both `EMBEDDING_HOST` and `EMBEDDING_PORT`, or neither; there is no default. | `11434` |

The file is plain `KEY=value` lines, one per key, no quotes and no spaces; blank lines and whole-line `#` comments
are fine (`deploy/site.env.example` is the template). Every key in it ships commented out, `LAN_CIDR` included,
so an unedited copy is refused: remove the `# ` from `LAN_CIDR` and write your own network, even if it happens to be
the example's `192.168.1.0/24`. **Create it before the first run:**

```bash
# install -d -m 0751 /etc/wiki-mirror
# install -m 0644 /root/site.env.example /etc/wiki-mirror/site.env     # copied to /root/ in step 1
# $EDITOR /etc/wiki-mirror/site.env                                   # uncomment and set LAN_CIDR
```

If you skip this, the installer copies the example there itself and stops, telling you to edit it. It stops the
same way while the file is still identical to the example: a firewall built from example values would lock your real
network out, so none is ever applied from them.

**What the installer accepts.** The firewall loads as root, so the file is read as data and never sourced, and each
value must be exactly a valid literal or the installer lists every problem and stops (a dry run lists them as
blockers):

* `LAN_CIDR`: four decimal octets 0-255 without leading zeros, then `/8` to `/32`, written as the network address
  (`192.168.1.0/24`, not `192.168.1.5/24`), and **inside a private block**: `10.0.0.0/8`, `172.16.0.0/12`,
  `192.168.0.0/16`, or the shared address space `100.64.0.0/10` (carrier-grade NAT and Tailscale-style overlays).
  The firewall admits SSH and the API from everything in `LAN_CIDR`, so a prefix shorter than `/8` is refused
  (`/0` would admit the whole internet, `128.0.0.0/1` half of it), and so is any network outside those four blocks:
  a public block as "the LAN" is the same hole at a smaller size.
* `EMBEDDING_HOST` (optional): a dotted-quad IPv4 address, not a name.
* `EMBEDDING_PORT` (optional): digits only, 1 to 65535, no leading zero. Set both embedding keys or neither.
* Only these three keys, each once. A quote, a space, a trailing comment, `export`, `$(...)` or anything else on a
  line is a problem, not something the installer tries to interpret.
* **Who owns the file.** It decides what a firewall applied as root admits, so the installer refuses a file that
  is not owned by root, that is writable by its group or by everyone, or that is a symbolic link, and builds
  nothing from it (`chown root:root /etc/wiki-mirror/site.env && chmod 0644 /etc/wiki-mirror/site.env`, after
  checking what it says). The copy the installer makes of the example is root:root 0644.
* **It will not lock you out.** Beyond the file itself, the installer stops when the SSH session running it comes
  from an IPv4 address outside `LAN_CIDR` (the firewall would let this session finish but refuse the next one from
  there; an IPv6 client or no SSH session is not checked), and when this box has no global IPv4 address inside
  `LAN_CIDR` (`ip -4 -o addr show scope global`; if `ip` cannot be run it warns and skips that check). A dry run
  lists both as blockers.

**Changing it later.** Edit the file and run `/opt/wiki-mirror/deploy/install.sh` again; it renders the firewall
template, installs the result only if it differs from `/etc/nftables.d/wiki-mirror.nft`, checks the whole ruleset
with `nft -c` and applies it. The install is transactional: the file it replaces is kept as
`/etc/nftables.d/wiki-mirror.nft.previous` until that check passes. If the check fails, the previous file is put
back byte for byte (or the new one removed if there was none, together with any include line or
`/etc/nftables.conf` this run added), `nft -f` is never run, and the installer stops, so the next boot never loads
a ruleset that failed. If it cannot undo something it says so in capitals; fix that before rebooting. A
`.previous` file left by an interrupted run stops the next run until you decide which file stands (the message says
how). `install.sh --show-firewall` prints the ruleset the current file produces and changes
nothing (no root needed). `update.sh` renders the same way each night and says so in its log when a commit changes
the ruleset for your site; it never applies it. A `LAN_CIDR` that does not contain the machine you connect from
locks out new connections from it once applied (the session that applies it survives). The installer catches this
for the SSH session it runs in, but not for a different machine you will connect from later, or for a console or
`pct enter` session: if you are locked out, recover from the Proxmox host as in
[Failure modes](#failure-modes-and-recovery), correct the file and run the installer again.

### 5. Run the installer

Run it as root on the box, with the two files from step 1 in `/root/`:

```bash
# /root/install.sh --dry-run        # every step, and anything that would stop the real run
# /root/install.sh                  # about 30 minutes the first time (Python compiles)
# /root/install.sh --auto-update    # the same, and also turn on the nightly self-update (see below)
```

`site.env.example` must sit beside `install.sh` when you run a copy of it (there is no checkout yet to find it in).

By default it clones this repository over anonymous HTTPS (`https://github.com/SFN-ALPHA/sfn-wiki-mirror.git`), so no
account or key is needed. To install from your own fork, pass `--repo <url>`; an SSH URL (`git@github.com:<you>/<fork>.git`)
needs the read-only deploy key described in [Private fork](#private-fork-the-deploy-key) below.

It is idempotent: re-run it after a failure, a restore, a site-file edit or a template change. It checks Debian
12/13, free disk (it warns when it is low; [SIZING.md](SIZING.md) has the figures), the site file, the snapshot
mount and writability and the resolver (inside `LAN_CIDR`), plus the deploy key for an SSH clone; installs packages;
creates the users and directories (among them `wikimirror-media` and `/var/lib/wiki-mirror/media`, for the reader's
image fetcher); builds CPython 3.13 from python.org source (checksum-verified); clones to
`/opt/wiki-mirror`; installs the package into a venv with every dependency at the exact version in
`deploy/constraints.txt`, from wheels only (nothing compiles on the box, nothing newer arrives by
accident); installs Qdrant 1.12.6 (checksum-verified; it leaves another version it finds in place, [Changing Qdrant's version](#changing-qdrants-version)); writes `mirror.yaml`, `qdrant.yaml`, a generated
`WIKI_MIRROR_API_KEY` and an empty `clients.json`; installs and enables the Qdrant unit, the API, the image fetcher
(which stays off until `media_contact` is set), the monthly build timer and the maintenance timer; installs the embed
and pages units without enabling them; installs the nightly update timer, enabling it only with `--auto-update`; renders the firewall from
the template and the site file and applies it; installs `/usr/local/bin/wiki-mirror` and `/usr/sbin/wiki-mirror`; and proves
Qdrant, the API and the firewall by behaviour (including a fetch as apt's own user).

It never starts a build, never prints a secret, and never overwrites an edited config or an edited site file.
`--adopt-config` replaces `mirror.yaml` or `qdrant.yaml` from the template and keeps a dated backup. Re-running it
never turns an enabled update timer off.

**The nightly self-update is opt-in.** With `--auto-update` (or later `systemctl enable --now
wiki-mirror-update.timer`) the box pulls the `main` branch at 02:20 local time and applies it as root. That means
the box runs whatever lands on the upstream `main` branch (or on your fork's, if you cloned a fork), as root,
unreviewed by you. Without it, nothing changes until you run `wiki-mirror update` yourself. See
[The nightly update](#the-nightly-update).

**Time zone.** If you enable the nightly update, it fires at 02:20 *local* time, so the container's time zone decides
when it runs: a new container is usually on UTC, so set yours once (`timedatectl set-timezone <Region/City>`; plain
`timedatectl` shows the current zone). The monthly build timer is in UTC on purpose and does not follow it.

#### Private fork: the deploy key

Only for an SSH clone URL (for example a private fork); SSH clones are supported from `github.com` only, and
any other host needs an `https://` URL. A URL carrying a user name, token or query string is refused. Create a
read-only GitHub deploy key on that repository,
separate from any other box's (GitHub refuses one key on two repositories, and a separate key can be revoked alone):

```bash
# install -d -m 0700 /root/.ssh
# ssh-keygen -t ed25519 -N '' -C "wiki-mirror-$(hostname)" -f /root/.ssh/wiki_mirror_deploy
# cat /root/.ssh/wiki_mirror_deploy.pub
```

On GitHub open the repository's Settings, Deploy keys, Add deploy key; paste the line; leave **Allow write access**
unchecked. Then run `/root/install.sh --repo git@github.com:<you>/<fork>.git`. The installer stops, before doing
anything long, if the key is missing or not registered, and prints these same steps.

### 6. Give clients their keys

The installer generates one primary key, `WIKI_MIRROR_API_KEY` in `/etc/wiki-mirror/mirror.env`
(root, 0600); it authenticates as the client `primary`. Give it to the primary client, the one application that will
call the API first, or leave it alone and issue every client a key of its own, which is better because the logs then
name the caller and one key can be revoked alone:

```bash
# wiki-mirror key add my-application
# wiki-mirror key add reader          # for people who read the mirror in a browser (The reader)
```

A browser cannot sign in with the primary key, so [the reader](#the-reader) needs a key of its own.

Each key is printed once. See [API.md](API.md#client-keys) and [MCP.md](MCP.md#client-setup) for what clients do
with it. If you must move the primary key to another machine without displaying it, compare fingerprints rather
than values (the two 12-character strings must match):

```bash
# sh -c "grep '^WIKI_MIRROR_API_KEY=' /etc/wiki-mirror/mirror.env | sha256sum | cut -c1-12"
```

Check the service answers (an unauthenticated call should print 401):

```bash
$ curl -s -o /dev/null -w '%{http_code}\n' http://<mirror-host>:8300/v1/wiki/health
```

## The `wiki-mirror` commands

| Command | What it does |
|---|---|
| `wiki-mirror status` | Services (with one line for the pages pass and one for the image fetcher), the mirror's health and, when it is `degraded`, each reason as a red line; the semantic index, the search modes a search can use now and, when `semantic` and `hybrid` are off, why; the maintenance job's last run, Qdrant's restarts and memory, and any collection the job holds; the build unit, the three timers, the checkout's commit, the firewall counters. Exits non-zero if the API does not answer. |
| `wiki-mirror build-now` | Starts the build unit in the background and returns. Resets the retry limit. Refuses if a build or a pages pass is running. |
| `wiki-mirror embed-now [--dry-run\|--full\|--repair [--dry-run]]` | Brings the semantic index up to the served snapshot ([below](#the-semantic-index-w2-the-first-embedding-run)), in the background, and returns: the first run, or one that was interrupted, resumes a full embedding; after that it is a catch-up of hours ([the monthly catch-up](#the-monthly-catch-up)), which also starts by itself after each successful build, so `embed-now` is for the first run and for resuming. Always writes the unit's argument file (`EMBED_ARGS=`, `EMBED_ARGS=--full` or `EMBED_ARGS=--repair`). Resets the retry limit. Refuses if a run, a build or a pages pass is going. `--dry-run` plans the catch-up in the foreground and prints its counts, writing nothing; run it first. `--full` embeds every passage into a new collection (days), on purpose only. `--repair` checks every point of the semantic collection against the article store of the snapshot it reflects and fixes the ones that disagree, in place and in hours, for a collection whose point count no longer matches its state ([A point count that differs from its state](#a-point-count-that-differs-from-its-state)); `--repair --dry-run` does the same read in the foreground, writes nothing and says what is wrong. `--repair` cannot be combined with `--full`. |
| `wiki-mirror pages-now` | Starts the reader's pages pass in the background and returns ([Article pages](#article-pages)). Refuses while a pass, a build or an embedding run is going or waiting to retry, or the build lock is held. |
| `wiki-mirror logs [api\|build\|embed\|pages\|media\|maintain\|qdrant]` | Follows a unit's journal (default `api`). For an idle build, embed, pages, media or maintenance unit it prints the last 100 lines instead. |
| `wiki-mirror update [--accept-format-change]` | The update ([below](#the-nightly-update)). |
| `wiki-mirror search "<query>" [limit] [--mode lexical\|semantic\|hybrid]` | A real query through the real API, default 5 results, in the keyword mode unless you ask for another. An unknown mode is refused before anything is sent. Put `--` before a query that starts with dashes. A `semantic` or `hybrid` search the service cannot serve prints its reason and exits 1 ([when a search says `semantic_unavailable`](#when-a-search-says-semantic_unavailable)); it never falls back to keywords. |
| `wiki-mirror key add <name>` / `list` / `revoke <name>` | Agent keys ([API.md](API.md#client-keys)). |

The two status lines read, for the pages pass: `RUNNING`, `complete`, `last run FAILED`, `stopped part way` or
`no pages pass yet`; for the fetcher, what systemd says (`active`, `inactive`, which is normal while `media_contact`
is unset, or a failure), and `not installed` where a unit is missing.

The Python entry point behind it is `python -m wiki_mirror <download|parse|index|build|embed|pages|media|maintain|serve|status|key>`.
`download`, `parse` and `index` run one stage by hand, for resuming one that failed. Exit codes: 0 success, 1 a
stage failed, 2 a configuration or usage error, or an `embed` that refuses to run and wants a person to decide (the
catch-up's safety valve and the like, [the monthly catch-up](#the-monthly-catch-up); systemd does not retry 2).
`maintain` is the maintenance job, which the timer runs ([The maintenance job](#the-maintenance-job)).

Settings are in `/etc/wiki-mirror/mirror.yaml` (every key commented at its default; an unknown key
fails the start). The primary key is never in it: the loader refuses an `api_key` there.

### What healthy looks like

`wiki-mirror status` should read: both services `active`; the build unit `idle, last run ok`; mirror `status ok` with
a snapshot date (`empty` before the first build, `building` during one, `degraded` if something is wrong, with each
reason on a red line under the table); a **Semantic index** section that reads `ready` (or `building its search
graph (N of M indexed)` while Qdrant works on it, which is normal after an embedding run) and never `paused` or
`optimizer failed`; a **Maintenance** section whose last run is under 15 minutes old (an hour is the limit), with Qdrant's
restarts after a failure at 0 or long ago, its memory well under its cap, and no problem lines; all three
timers enabled (the update timer only if you chose it); a `last update` row whose outcome is `updated` or
`current`; and **`service_refused` at 0**.
Anything above 0 there means the image fetcher tried to reach something on this box other than DNS (the check under
[Images](#images) does that on purpose), Qdrant tried to open an outbound connection, which it never should, or the
API user tried one other than to the embedding server (its one permitted connection, and only on a box that names one in
`site.env`): read the kernel log on the Proxmox host (`journalctl -k | grep wiki-mirror`). The Semantic index section
also lists the search modes a search can use now (`lexical, semantic, hybrid` once the semantic index is complete and
of the snapshot being served) and, if `semantic` and `hybrid` are off, the reason.

Other checks:

```bash
# wiki-mirror search "Albert Einstein"      # a real query; the article should come first
# nft list counters                   # in_refused / out_refused / service_refused
$ curl -s -o /dev/null -w '%{http_code}\n' http://<mirror-host>:8300/v1/wiki/health   # 401 without a key: up, key required
```

## The reader

Web pages for searching and reading the mirror, served by the API process on its own port. The reader itself needs
nothing installed, enabled or opened in the firewall: it arrives with the code, and input to :8300 from `LAN_CIDR` is
already allowed. Two extras need a step: [Article pages](#article-pages) and [Images](#images). Routes and statuses:
[API.md](API.md#the-reader). The decisions: [D19](DECISIONS.md#d19), [D21](DECISIONS.md#d21),
[D22](DECISIONS.md#d22).

**Sign a browser in.**

1. On the box, make a key for it (printed once):

   ```bash
   # wiki-mirror key add reader
   ```

2. Open `http://<mirror-host>:8300/reader/`. The sign-in page appears; paste the key. The primary key is refused.
3. The browser stays signed in for 30 days.

**Sign out** with the button on the settings page. **Revoke** with `wiki-mirror key revoke reader`: every browser
using that key is signed out within about five seconds. Make a new one with `wiki-mirror key add reader`. To be able
to withdraw one person's access alone, give each a key under a name of their own.

The service is plain HTTP, so the key crosses the LAN in clear and sits in the browser's cookie. Whoever copies it can
also call the API with it; revoke it if that could have happened.

**What is there.** The home page and the header search box (one "Search" button: an exact title or redirect opens its
article, anything else lists results), article pages, "Random article", and:

* **Search lab** (`/reader/lab`): one question through `lexical`, `semantic` and `hybrid` side by side, with each
  mode's latency and a marker on articles more than one mode found. Use it to see what each mode finds and misses.
* **Settings** (`/reader/settings`): this browser's preferences (theme, text size, search method, results per
  search, images); the mirror's status, reasons, snapshot, article and passage counts, search modes and, if not all
  modes are usable, why; the semantic index (below); article pages; images; "Re-check every cached image"; and sign
  out.

**The semantic index on the settings page.** One section says where the semantic index stands:

| It says | Means |
|---|---|
| Ready | `semantic` and `hybrid` searches can be served |
| Embedding the corpus, with a progress bar, percent, counts, time remaining and when it was last updated | The first embedding run is going ([the first embedding run](#the-semantic-index-w2-the-first-embedding-run)) |
| Catching up to the new snapshot (applying changes, then verifying), with the same figures | The monthly catch-up is going ([the monthly catch-up](#the-monthly-catch-up)). The percentage is of the pages the catch-up has to change, and starts again from 0 for the verify phase |
| Repairing, with the same figures | `embed-now --repair` is going |
| No progress since a time | A run published progress and then nothing for 10 minutes: it stopped, or is between steps. `wiki-mirror status` and `wiki-mirror logs embed` say which |
| Not searchable now, with the reason | The index exists but cannot be used with the snapshot served, for one of the reasons in [When a search says `semantic_unavailable`](#when-a-search-says-semantic_unavailable). After a catch-up Qdrant indexes the new passages for 1 to 2 hours; "Indexed by Qdrant" shows how far that is, and no time is computed for it |
| Not available, with the reason | There is no semantic index, or Qdrant could not be asked |

The time remaining is the run's own estimate, the one in its log line, so it is as rough as that: early in a run it
swings, and it knows nothing of the steps a run does after its last page (the final count, Qdrant's indexing).

**Search is automatic** ([D20](DECISIONS.md#d20)). Nobody picks a mode: a search runs `hybrid` (keyword and meaning
together), and the results page says "Searched by keyword and by meaning". A browser can fix one method instead on the
settings page ("Search method": Automatic, Keyword, Semantic or Hybrid).

**When semantic search is unavailable**, an automatic search still answers: it shows keyword results under the line
"Keyword results only. Search by meaning is unavailable right now:" and the reason (the same sentences as in
[When a search says `semantic_unavailable`](#when-a-search-says-semantic_unavailable)). Expect that line for a few
hours after each monthly build, until the catch-up has finished and Qdrant has indexed it, and always on a box with no
semantic index. A browser that fixed `semantic` or `hybrid` in its settings gets "This search method is unavailable"
with the reason, no results, and a link to search automatically; a fixed method is never replaced. The lab shows the
reason in that column and still answers in the others.

### Article pages

An article has two views. The **page view** is the article as Wikipedia renders it, with links to local articles,
tables, the infobox and references. It comes from a pages file of cleaned HTML, one for each snapshot
([D21](DECISIONS.md#d21)). The **text view** is the plain text the mirror stores (what agents read): headings, lists,
the infobox and data tables, with no links, references or images. A link under the title switches between them.

**Until a pages file exists**, every article shows the text view with the line "Shown as text: this snapshot's article
pages have not been built yet." The settings page says the same under "Article pages". The time and size below are
from the one pass that has run over a whole snapshot, on the reference box on 2026-12-30.

**The first pass is yours to start**, on the box:

```bash
# wiki-mirror pages-now
# wiki-mirror logs pages            # follow it (chunks done, pages)
# wiki-mirror status                # the wiki-mirror-pages.service line
# systemctl stop wiki-mirror-pages  # stop it
```

It reads the newest indexed snapshot's chunks on the NAS, downloads nothing, and takes **about 5 hours** with five
workers (4 h 41 min measured) and **about 51 GB** of local disk for this snapshot's file (two snapshots are
normally kept, [Memory and disk guidance](#memory-and-disk-guidance)). It refuses to start a new file without room
for it above `min_free_disk_gb`. Pages appear in the reader when the whole pass has finished, not before; the settings
page shows its progress, and the log gets a line every ten chunks, so expect several minutes of silence at the start.

**It is limited by CPU, not memory.** Each of the `parse_workers` processes (5 by default) keeps one core busy for the
whole pass, about 190 s of CPU a chunk. The reference box has 6 cores, so five workers already use what it has; on
a box with more cores, more workers should shorten the pass (not measured). The processes held about
0.5 GB between them. The unit's memory figure sits at its 4G cap all the same, because the kernel counts the file
cache of what the pass reads and writes; that is reclaimed and is not a sign of trouble.

**It resumes.** A stop, a failure or a reboot keeps the chunks done; run `wiki-mirror pages-now` again. Nothing
restarts it by itself. While it runs it holds the build lock: `build-now` and `embed-now` refuse, a monthly build
waits and retries, and the nightly update defers.

**After the first pass it runs every month by itself**, after the catch-up (build, then catch-up, then pages). From the
moment the new snapshot is served until the pass ends, the reader shows the text view and says why. A catch-up that
uses up its retries starts no pages pass that month; `wiki-mirror pages-now` starts it by hand.

**A page is shown only when it is safe and current:** of the same revision as the stored text, and written by a cleaner
version still served. Otherwise the text view says why.

### Images

Pages name their images, and the mirror holds no copies until you set it up. With the browser's images setting at its
default, a browser loads an image the box has no copy of from Wikimedia. The image fetcher keeps copies of the images of
the articles people read ([D22](DECISIONS.md#d22)). It runs on the reference box since 2026-12-30: the first image
asked for was redirected to Wikimedia, and eight seconds later the same request was answered from the box's copy.

**Turn local copies on:**

1. On a box installed before the fetcher existed, run `/opt/wiki-mirror/deploy/install.sh` again. It adds the user
   `wikimirror-media`, the directory `/var/lib/wiki-mirror/media`, the firewall rule, and enables the unit. The nightly
   update does none of this.
2. In `/etc/wiki-mirror/mirror.yaml` set `media_contact` to an email address or URL that Wikimedia can use to reach
   you, for example `ops@example.org`. Their User-Agent policy asks for it. It is sent to Wikimedia with the fetcher's
   requests and nowhere else, and never logged. It must be 3 to 200 printable ASCII characters, with no parentheses and
   no space at either end.
3. `systemctl restart wiki-mirror-media`

**Check it**, on the box:

```bash
# getent ahostsv4 upload.wikimedia.org thumb.wikimedia.org
# runuser -u wikimirror-media -- curl -sS --max-time 5 http://127.0.0.1:6333/healthz
```

Every address the first prints must be inside the set under [Network](#network). The second must fail at once, because
the fetcher may not reach Qdrant; `wiki-mirror status` then shows the `service_refused` counter higher.

Without a contact the unit exits at once, opens nothing and stays inactive.

**Each browser chooses** on the settings page:

| Images setting | The box's copy | Images the box lacks |
|---|---|---|
| Local copies, and Wikimedia for the rest (default) | Shown | Loaded from Wikimedia by the browser, and queued for the fetcher |
| Local copies only | Shown | Not shown |
| No images | Not shown | Not shown |

**What Wikimedia sees.** With the default setting, the reading device's address, which images it loads, and the
mirror's origin as referrer, never the article's address. The other two settings send nothing from the browser. The
fetcher also sends its requests, with your contact address, from the box.

**Two tools.** "Refresh this article's images" (at the foot of a page view) asks the fetcher to check that article's
images now. "Re-check every cached image" (settings) checks every copy again, one at a time at the fetcher's usual
pace.

**The fetcher's pace and limits.** At most one request a second on one connection, no redirect followed, 20 MiB a file
at most. A copy viewed 30 days or more after its last check is checked again. When the cache passes `media_cache_gb`,
the copies viewed longest ago are deleted, down to 95% of the cap. SVG originals are never saved. After a 429 or 503 it
pauses (at least a minute, at most an hour).

**The statistics** on the settings page are counts since the cache was made; no image or article is named.

| Line | Means |
|---|---|
| Fetcher | `Running`, `Paused until` a time (Wikimedia asked it to slow down), `Off` with the reason, or `Not running` (no statistics yet) |
| Cache | Size against the cap, and the number of files |
| Articles viewed | Article pages shown |
| Images shown from this box / from Wikimedia | Image loads answered by a copy, or redirected |
| Downloaded | Files and bytes fetched |
| Re-checked / Updated / Removed upstream | Copies checked again; found changed and replaced; found deleted at Wikimedia and removed |
| Removed to stay under the cap | Copies deleted for room |
| Failures | Requests that failed or were refused |
| Waiting to be fetched | The queue, held in memory: a restart forgets it, and the next view asks again |
| Last throttled by Wikimedia | When, or `never` |
| Last report | When the fetcher last wrote these figures. Not a heartbeat: an idle or hung fetcher writes nothing |

The cache is the only trace of what was read: its files, and a private index (image names and when each was last
viewed) that only the fetcher's user can read. An update restarts a running fetcher, so it does not stay on
replaced code ([The nightly update](#the-nightly-update)).

**In the log.** Query text, titles and keys are never written.

```bash
# journalctl -u wiki-mirror | grep -E 'wiki_mirror\.reader|sign-in|cross-site'
```

| The line says | Means |
|---|---|
| `reader sign-in request=... client=<name>` | A browser signed in |
| `reader sign-in failed request=... reason=key` (or `primary`) | A wrong or revoked key, or the primary key, was pasted |
| `sign-in required request=...` | A page was asked for without a usable key |
| `cross-site request refused request=...` | A form post was answered 403 ([Failure modes](#failure-modes-and-recovery)) |
| `search request=...`, `article request=...`, `lab request=...` | Use of the pages, with the client's name and counts; a search line names the mode asked for and the one that answered (`used=`) |
| `automatic search fell back request=... client=... kind=...` | An automatic search could not use `hybrid` and answered with keywords; `kind` says what failed (`unpaired`: the semantic index is not usable now; the others are the embedding server's) |

## The first build

```bash
# wiki-mirror status                      # the API is up; the mirror says "empty"
# wiki-mirror build-now                   # starts the build in the background
# wiki-mirror logs build                  # follow it
```

The operator chooses when. The build downloads the whole snapshot (435 chunks, about 150 GB, 236-372 MB each) to
the NAS, parses it into the article store and indexes the passages. Download alone is roughly an hour. The first
build, 2026-10-17 15:45Z to 10-18 05:12Z, took under 14 hours end to end, with indexing at 1,150-1,500
passages/s on CPU alone. It is checkpointed per chunk: stop it, reboot, lose power, and `wiki-mirror build-now`
resumes. The previous snapshot, if any, keeps serving until the new one is complete.

**No restart afterwards.** When the index stage moves the Qdrant alias, the running API notices within 30
seconds, opens the new snapshot's article store read-only, switches to it for new requests and closes the old
store when its last request ends. If the new store cannot be opened, the API keeps serving the old snapshot and
`wiki-mirror status` says `degraded`; fixing the cause is enough, it retries every 30 seconds.

### What a build refuses, and what it leaves behind

* **One at a time.** A lock (`state/build.lock`, released when the process ends, even by `kill -9`) means a
  second `build`, `parse`, `index` or `download` exits 1 with "a build is already running" and changes nothing.
* **Not enough disk.** Before creating a store or collection it checks free space against `min_free_disk_gb`
  (20; `0` turns the check off).
* **A damaged chunk** (truncated or corrupt `.tar.gz`) fails the parse; the build deletes that file and its
  `.etag`, so the next `wiki-mirror build-now` downloads it again.
* **A finished store is never reopened for writing.** If Enterprise now lists different chunks for a date whose
  store is complete, the build fails rather than mix two versions.
* **Cleanup after a swap.** Article stores and index states older than the serving snapshot and the one kept as
  the way back are deleted, and so are superseded Qdrant collections. The collection just replaced is the way back
  for 48 hours, then the maintenance job deletes it ([D23](DECISIONS.md#d23)). The article store the semantic index is
  paired with is kept as well, so there can be three stores on disk while the semantic index lags
  ([D13](DECISIONS.md#d13)); if Qdrant cannot say where the semantic alias points, the build deletes no local file
  and logs a warning (`prune_skipped_semantic_alias_unknown`). Newer files, the resumable work of an unfinished
  build, are left alone.
* **The chunker.** Each index records the settings that cut its passages. If the code's change later, the API
  logs a warning and `wiki-mirror status` reads `degraded` until the index is rebuilt. A build never resumes an index
  cut by another chunker, and it refuses to touch the collection that is serving without a usable index state
  ("delete the collection by hand to rebuild it").
* **Passages carry a text hash.** A search drops a hit whose hash differs from the stored article's and logs the
  page id. In normal running that never happens; a burst of such lines means the index and the store are not
  from the same text (for example a store re-parsed under a newer parser while the old index serves): rebuild
  the index.
* **The parser version.** A parse resumed by code with a different parser version fails. Delete the unfinished
  store (`articles/<identifier>_<date>.db`) and run `wiki-mirror build-now`.
* **Qdrant segments are capped** (`max_segment_size` 400,000 KB, one optimization at a time) so a merge fits
  memory. A collection made before that can be changed live:
  `curl -X PATCH http://127.0.0.1:6333/collections/<name> -H 'Content-Type: application/json' -d '{"optimizers_config": {"max_segment_size": 400000, "max_optimization_threads": 1}}'`.

**A failed build is retried, then it stops.** The unit is `Restart=on-failure` with `RestartSec=1h` and a limit of
six starts in a day: the first run and five hourly retries, each resuming from its checkpoints. After that it
stays `failed` until `wiki-mirror build-now`. Exit 2 is never retried. Every failure is also written to the build state
with a short reason (no secrets), so `wiki-mirror status` and `/v1/wiki/health` show `degraded` with it.

**Download budget.** The free tier allows 30 full-snapshot and 1,500 chunk downloads a month. A full pull is 435
chunks. The service refuses to start a download past `monthly_chunk_budget` (1,200), so a failure loop cannot
spend the month; two full pulls fit with room for retries. If the budget is spent, the build says so and waits
for the 1st.

## The semantic index (W2): the first embedding run

The keyword index answers search alone until the semantic index exists. `wiki-mirror embed-now` embeds every passage
through an Ollama-compatible embedding server into a second Qdrant collection, `wikipedia_semantic_<born>`. It takes
about two days for the current snapshot's roughly 41.8M passages (about three with Qdrant's search-graph build). The API reads the new collection only once the run is complete and a search
asks for `semantic` or `hybrid` ([Turning on semantic and hybrid search](#turning-on-semantic-and-hybrid-search)),
so the API and the keyword index are untouched while it runs. It needs a finished keyword build first (it embeds the store
that build serves), and the run stops with "there is no lexical collection to embed from" if there is none.

This section is the first, full run. Every later month is a **catch-up** of that collection in place, which embeds only
what changed and takes hours: [The monthly catch-up](#the-monthly-catch-up) below. The same `embed-now` does either;
`embed` decides by what it finds (no semantic collection, or an unfinished full one: a full run; a complete one older
than the keyword index: a catch-up). The catch-up also starts by itself after each successful build; the first run
never does ([D15](DECISIONS.md#d15)).

### The embedding server

The mirror speaks Ollama's embedding API and nothing else: `POST <embedding_url>/api/embed` with
`{"model": "bge-m3", "input": [...]}`, answered by `{"embeddings": [...]}`. Two setups are supported: one Ollama
node, or an Ollama-compatible cluster behind one URL. Either way the work runs on your own hardware.

**One Ollama node.** A machine with a GPU on the LAN, or this box itself if it has a GPU passed through.

1. On the node, fetch the model: `ollama pull bge-m3`.
2. Ollama listens only on `127.0.0.1` by default. For the mirror to reach a node on the LAN, run
   `systemctl edit ollama` on the node, add the lines below, then `systemctl restart ollama`:
   ```ini
   [Service]
   Environment="OLLAMA_HOST=0.0.0.0:11434"
   Environment="OLLAMA_NUM_PARALLEL=4"
   ```
   `OLLAMA_NUM_PARALLEL` is how many requests the model serves at once; the rest wait in Ollama's queue. Ollama has no
   authentication, so anyone who can reach the port can use it: limit port 11434 to the mirror's address in the
   node's own firewall.
3. On the mirror:
   * In `site.env`, set `EMBEDDING_HOST=<node IPv4>` and `EMBEDDING_PORT=11434`, then apply with `install.sh`.
   * In `mirror.yaml`, set `embedding_url: http://<node IPv4>:11434` and `embedding_concurrency` a little above
     `OLLAMA_NUM_PARALLEL` (6 for 4). More only waits in Ollama's queue; fewer leaves the GPU idle between replies.
   * No key file is needed.

   **For Ollama on this box**, use `embedding_url: http://127.0.0.1:11434` and leave the embedding pair out of
   `site.env`: the firewall already admits loopback to every user but the image fetcher. Do this only with a GPU. On the CPU, about 41.8M passages take weeks.

Ollama unloads a model after five idle minutes (`OLLAMA_KEEP_ALIVE`). A continuous run keeps it loaded. After a
pause, the first requests wait while it loads again, which the run's retries absorb.

**An Ollama-compatible cluster.** A router or load balancer in front of several Ollama nodes, presenting one URL. The
mirror sends everything to that one URL and does not spread requests across nodes itself, so a cluster needs a single
front end. What the cluster must do:

* **Answer a batched request with one vector per input, in order.** Some routers have returned only the first vector
  of a batch. The run stops rather than pad, and the check in step 1 below catches it before you start.
* **Run the same bge-m3 build on every node**, so a passage gets the same vector whichever node embeds it. The
  canary in [EVALUATION.md](EVALUATION.md) embeds one text many times and compares the results; run it again after
  any node upgrade.
* **Say "busy" with 429 or 503**, ideally with `Retry-After` in seconds. The run waits and retries each request for up
  to 15 minutes. 500, 502 and 504, timeouts and dropped connections are retried the same way. 400, 401, 403 and 404
  stop the run at once.

Settings for a cluster:

* `EMBEDDING_HOST` and `EMBEDDING_PORT` are the router's.
* If the router authenticates its clients, issue one key for the mirror alone and write it to the key file (step 2
  below).
* If the router has a background-priority header, set it in `embedding_headers`, so the bulk run yields to
  interactive traffic: for example `embedding_headers: {X-Priority: "3"}`.
* Start at the defaults: 16 requests in flight and 8 texts per request. They were measured on a four-node router,
  where more requests only queued and larger batches did not help ([EVALUATION.md](EVALUATION.md)). A smaller
  cluster wants fewer requests in flight, about four per node.

**Either way:**

* Write `embedding_url` with the IPv4 address and the port you gave as `EMBEDDING_HOST` and `EMBEDDING_PORT`. The
  firewall admits that one address and port. For the embedding run a hostname works only if it resolves to it; for
  the API's own searches ([below](#turning-on-semantic-and-hybrid-search)) it does not work at all, because the
  API user is refused DNS along with everything else, so the URL must hold the address itself.
* The model is bge-m3 at 1,024 dimensions, the one the evaluation measured. `embedding_model` and
  `embedding_dimensions` can name another, but its quality is unmeasured, and it needs a new collection: a resume
  refuses a model change.

**Not supported:** servers that speak only the OpenAI-style `/v1/embeddings` API (vLLM, Text Embeddings Inference,
LiteLLM and the like), and hosted embedding services.

### Before the first run

1. **Check the server answers one vector per text.** A server that returns fewer vectors than texts stops the run
   (by design, never padded), so try a two-text request first:
   `curl -s -H "Authorization: Bearer $EMBEDDING_API_KEY" -d '{"model":"bge-m3","input":["a","b"]}' <url>/api/embed`
   should show two vectors of 1024 numbers.
2. **Write the key file, if the server wants a key.** In a root shell, so the key never reaches a command line or a
   log (a server without authentication needs no file):
   ```bash
   # read -r -s -p 'Embedding key: ' k; echo
   # ( umask 077; printf 'EMBEDDING_API_KEY=%s\n' "$k" > /etc/wiki-mirror/embedding.env ); unset k
   # chown wikimirror-sync:wikimirror /etc/wiki-mirror/embedding.env; chmod 0600 /etc/wiki-mirror/embedding.env
   ```
   Only the embed unit loads this file. The key is sent as a bearer header and never appears in a setting, a log or
   the state file.
3. **Set `embedding_url`** in `/etc/wiki-mirror/mirror.yaml` (the server's origin, e.g. `http://192.168.1.60:11434`;
   the firewall must admit `wikimirror-sync` to it: `EMBEDDING_HOST` and `EMBEDDING_PORT` in `site.env`, applied
   with `install.sh`; per setup, see [The embedding server](#the-embedding-server)). The other `embedding_*` keys have
   the measured cluster defaults (16 requests in flight, 8 texts per request; lower the first for one Ollama node);
   `embedding_headers` can carry a background-priority header such as `X-Priority: 3` if the server has
   one. Without `embedding_url` the command exits 2.
4. **Give the container 32 GB of RAM** (`pct set <ctid> -memory 32768` on the host, live for an LXC; 8 GB is the
   minimum for the keyword index alone). The semantic index keeps its vectors, its HNSW graph and its binary-quantized
   copy on disk ([D8](DECISIONS.md#d8)), so beside the keyword index's 4.3 GB Qdrant pins only about 2.7 GB of
   per-point bookkeeping (7.4-7.5 GB at rest, measured after the first rebuild); the files in use are
   cached in the RAM that is left, which is why 32 GB is still the size to give. Disk needs about 100 GB more than
   today (the float16 vectors about 85 GB, the binary copy 5.3 GB, the graph about 10 GB, plus payload); the run refuses to create the collection below `min_free_disk_gb`.
   Qdrant's cap in the unit (`MemoryMax`) is 28G, lowered to 24G by the build unit for its own run, which on a 32 GB box
   leaves the other units their caps and Qdrant its cache ([the memory table](#memory-and-disk-guidance));
   `wiki-mirror update` installs the unit as it is.

Then:

```bash
# wiki-mirror embed-now          # starts the unit in the background and returns
# wiki-mirror logs embed         # follow it: a progress line each minute (articles, passages/s, time left)
```

What it reads and writes:

* **It reads** the article store that the live keyword collection serves, and cuts the same passages the keyword
  build cut.
* **It publishes its progress** to `state/semantic_progress.json` whenever it logs a progress line: the collection,
  what it is doing, done of total and the seconds left at its own rate. The catch-up (apply, then verify) and the
  repair do the same. Health shows it as `semantic_progress` ([API.md](API.md#get-v1wikihealth)) and the reader's
  settings page as percent complete and time remaining ([The reader](#the-reader)). The file is advisory: nothing
  decides anything from it, a failure to write it never stops a run, a run that completes removes it, and one that
  fails or is killed leaves its last record, which health reports as `stalled` after 10 minutes.
* **It writes** the collection `wikipedia_semantic_<born>` and its state file `state/index_semantic_<born>.json`
  (`<born>` is the date tag of that store's snapshot). When every passage is in, it switches HNSW on and moves the
  alias `wikipedia_semantic` to the collection, with the graph and the binary copy on disk. Qdrant then builds the
  graphs in the background, on disk, one optimization job at a time across the node (Qdrant's CPU budget admits one;
  `SEMANTIC_OPTIMIZATION_THREADS` is 2 but never ran two at once, [D17](DECISIONS.md#d17)), which takes hours
  after the run (a new collection is created with the 10 GB segment cap, `SEMANTIC_MAX_SEGMENT_KB`, [D9](DECISIONS.md#d9),
  so its segments are merged as they are built): on the maintainer's box about 4 h 38 min had built 62% of the graph before the 2026-10-23 incident
  ([D8](DECISIONS.md#d8)), at about 93,000 passages a minute. Watch it in `wiki-mirror status` (Semantic index:
  `building its search graph (N of M indexed)` until `ready`), or `curl -s localhost:6333/collections/wikipedia_semantic`
  until its `status` is `green` (semantic search itself comes on sooner, once at most 50,000 points are unindexed,
  [D17](DECISIONS.md#d17)). The build is Qdrant's own and survives a restart only with help: a restart in the
  middle leaves the collection `grey` (paused) and the maintenance job resumes it within 15 minutes ([The
  maintenance job](#the-maintenance-job)). Search uses the collection only for `semantic` and `hybrid` requests
  ([D10](DECISIONS.md#d10)).
* **It holds the build lock for the whole run**, so the monthly build waits (exits 1, "a build is already running")
  until the embedding is done, and `wiki-mirror update` defers the same way.
* **A failure does not turn health `degraded`:** the embed stage never writes the build state.

### Interruptions and resuming

The run is built to be stopped. Articles are embedded in page-id order, in windows of 64. A window is upserted into
Qdrant, and only when Qdrant has confirmed it is the checkpoint (`last_page_id` in the state file) moved past it. The
state file is written atomically (a temporary file, then a rename), so a crash never leaves a torn one. So the rule
is: **every article at or below `last_page_id` is fully in Qdrant.** Points beyond it may exist, when a crash fell
between an upsert and the state write; they are harmless, because a passage's point id is fixed by its article and
passage number, and the resume writes them again.

A resume checks two things before it embeds anything:

1. **The settings.** The state records the chunker, model, dimensions and text form. If any differs from the running
   configuration the run stops and says which (mixing two models' vectors in one collection ruins it silently).
2. **The contents.** It asks Qdrant for the exact number of points with a page id at or below the checkpoint and
   compares it with the passage count in the state. If they match, the log says `checkpoint verified` and the run
   goes on. If they do not, Qdrant has lost some of what the checkpoint promised, which is what a power loss or a
   host crash can do to the tail of its write-ahead log while the state file survives. The log then warns
   (`the checkpoint at page id N ... does not match Qdrant`), the checkpoint steps back to just before the highest
   article still there, the counts are taken again, the corrected state is written, and the run embeds from that
   point. The highest surviving article is embedded again in full because it may be only partly written. Qdrant loses
   a tail, not the middle, so nothing below that article is missing. With no points left at all the run starts
   over from the first article. The check is one exact count over the points at or below the checkpoint, about half a
   minute on 41 million points (so a resume is quiet for that long before its first line); it runs only on a resume,
   never for a new run or a finished one. A
   finished run (`complete` in the state) is left alone and rescans nothing.

The state file and the collection must come as a pair. A collection with no usable state is refused and never
deleted for you: days of vectors are not discarded on a guess. A state file whose collection is gone starts the
run over, with a warning. The closing step, HNSW on and the alias, is idempotent, so a run that died in it repeats it.

What happens when something goes wrong:

| Event | What happens |
|---|---|
| Crash, server error, Qdrant restart | The unit waits 15 minutes and starts again, which resumes. Up to six starts in a day (the first and five retries); after that the unit stays `failed` until `wiki-mirror embed-now`. |
| Embedding server slow or down | Each request is retried for up to 15 minutes (backoff, and `Retry-After` is honoured), then the run fails and the unit's retry takes over. |
| A refusal (400, 401, 403, 404) or a reply of the wrong shape | The run stops at once with a fixed message that says what to check, never the key or any text. Fewer vectors than texts, a wrong-sized vector or a non-number are all refused; nothing is padded. Fix the cause, then `wiki-mirror embed-now`. |
| `systemctl stop wiki-mirror-embed` | The process is stopped where it is and the unit does not retry (a stop is not a failure). Windows in flight are repeated. `wiki-mirror embed-now` resumes. |
| Reboot of the box or container | It does **not** restart by itself: the unit is not enabled and has no timer (it starts only after a successful build). Run `wiki-mirror embed-now`. |
| Power loss | The resume verification catches a lost tail and steps back (above). |
| Deploying new code mid-run | The updater defers while the build lock is held. Stop the unit (`systemctl stop wiki-mirror-embed`), run `wiki-mirror update`, then `wiki-mirror embed-now`. If the new code cuts passages differently or changes the text form, the resume is refused (below). |

An interruption costs at most the windows that were in flight, a couple of minutes of work, plus, after a power
loss, whatever Qdrant lost. To start over on purpose, delete the collection (`curl -X DELETE
http://127.0.0.1:6333/collections/wikipedia_semantic_<born>`) and its state file together.

### The monthly catch-up

After each monthly keyword build the semantic index is still of the month before, so `semantic` and `hybrid` answer
`503` until it is brought forward. `wiki-mirror embed-now` does that by itself: `embed` sees a complete semantic
collection older than the keyword index and **catches it up in place**, embedding only text that is new
([D14](DECISIONS.md#d14); [ROADMAP.md](ROADMAP.md#the-semantic-catch-up)). A full run, a new collection of every
passage (about two days of embedding, about three with Qdrant's search-graph build), is only the first run, the resume of an unfinished one, or `wiki-mirror embed-now --full`,
which you ask for on purpose.

The catch-up is the second step of the month (build, catch-up, pages). When it ends in success (including "nothing to
do") or in a refusal (exit 2), its unit starts the reader's [pages pass](#article-pages), but only once a first pass
has been run by hand.

**When.** By itself, since 2026-12-03 ([D15](DECISIONS.md#d15)): `wiki-mirror-build.service` has
`OnSuccess=wiki-mirror-embed.service`, so a build that succeeds starts the embed unit with `--catch-up-only`, which
does a catch-up if one is due and otherwise exits 0 having started nothing (no semantic index, an unfinished first
run, nothing to do, no `embedding_url`). It never starts a full run. The run holds the build lock for hours, so the
nightly update defers meanwhile and the next month's build would wait. Run `wiki-mirror embed-now` by hand for the
first run (the full embedding), after a refusal is resolved, after a failure past the unit's retries, after a reboot
mid-run (the unit is not enabled), and as the fallback if the automatic start did not happen. If a catch-up does not
finish within 2 days of a build, health goes `degraded` (below). The first catch-up, October to November, ran by hand
on 2026-11-29; the December build (2026-12-02) passed unattended, and its catch-up was started by hand on
2026-12-03 (below). `OnSuccess=` is untested on the box's systemd 252 until the build of
2027-01-02. The store of the snapshot the semantic index reflects must still be on the box
([D13](DECISIONS.md#d13)).

**1. A dry run first.**

```bash
# wiki-mirror embed-now --dry-run
```

It runs in the foreground as `wikimirror-sync`, plans the catch-up and prints one line, writing nothing and
embedding nothing (it needs no embedding key and does not read `embedding.env`). Expect about 6 minutes on the
reference box (6 min 15 s measured on 2026-11-29; it was about 30 minutes before the signature scan read on four
threads per store, and a box whose article stores are not on a 16K ZFS dataset will be slower): it reads the
signatures of both stores, then counts the collection's points exactly. It refuses to run while the embed or the
build unit is active, and takes the build lock while it plans. The line looks like

```
catch-up 20261001 -> 20261101, dry run, nothing written: pages listed added=<n> removed=<n> changed=<n> renamed=<n> disambiguation=<n> recheck=0; <N> points held now
```

All numbers are counts. **Read them like this:** `added`, `removed`, `changed` (text) and `renamed` (title) are the
pages that need real work, and together they must stay under 40% of the articles of the old snapshot
(`wiki-mirror status` shows the count; the 40% is the safety valve). One month measured 12.25% changed plus about 0.4%
added, removed or renamed (October to November: 888,717 changed, 19,602 added, 8,358 removed, 1,863 renamed and 24
disambiguation-only), and a two-month gap should be 20% to 25%; a plan near 100% means the parser or the
store changed, not Wikipedia, and it will refuse. `disambiguation` (a flag flip, a payload write) and `recheck`
(always 0 on a first plan) do not count against it. `<N> points held now` is the exact point count, which was
checked against the state's: the 41.7 million of the reference box. If the plan would refuse, the dry run prints the
reason and exits 2 (below), having written nothing.

**2. The run.**

```bash
# wiki-mirror embed-now            # starts the unit in the background and returns
# wiki-mirror logs embed           # follow it
```

Four phases, all in the log, counts and page ids only (never a title or text):

| Phase | What you see | How long (estimates from the 2026-11-29 measurements) |
|---|---|---|
| Plan | `catch-up plan: <n> pages compared`, then `catch-up <name>: <A> -> <T> lists <n> added, ...`. Nothing is written until the valve and the disk floor pass. | About 6 minutes (6 min 15 s measured). |
| Apply | A line a minute: `applied <n> of <total> listed pages (<%>); <n> embedded, <n> moved, <n> kept, <n> deleted; <rate> passages/s over the last <s> s; about <time> left; busy: build <s> s, embed wait <s> s, write <s> s`. The busy seconds are per stage since the previous line; the stages overlap, so the largest one is what paces the run. `build` is the wall seconds the apply loop waited for the next window to be assembled (pages are prepared by four threads ahead of it), so a small `build` means the write or the embedding is the limit ([D16](DECISIONS.md#d16)). A kept passage is written by the keys that differ, one Qdrant operation for the points of a page that need the same ones; `kept` still counts points. | Measured for October to November (2026-11-29): about 3.5 hours, at 420-650 passages/s written; 1,719,115 embedded (about 136 a second), 294,610 moved, 6,005,866 kept, 81,570 deleted. Two limits met: the catch-up kept at most about 16 embedding requests open (windows of at most 32 vectors, about 65,000 of them, since raised to 1,024), and the three bge-m3 nodes then serving were near their capacity (30k tokens/s, real passages averaging 209 tokens). A load test on 2026-12-01 with five nodes measured 45-50k tokens/s, about 210-240 passages/s; set `embedding_concurrency` above the cluster's slots (the reference box: 32, with `embedding_batch` 16). Expect about 2 hours for a month like November on that cluster, longer for a two-month gap. |
| Verify | `verifying <n> listed pages`: every listed page's points are read back, then the exact point count. | About 5 minutes for 918,564 listed pages, then a 60 s settle (2026-11-29). |
| Settle | `verified; waiting 60 s for what was written to reach the disk`, a second count, then `catch-up <name> complete: now reflects snapshot <T> with <N> points (...)`. | 60 seconds. |

**Success** is that last line, `wiki-mirror status` showing the semantic index `ready` and `search modes: lexical,
semantic, hybrid`, and the unit back to inactive (a finished oneshot). `wiki-mirror search --mode semantic "<question>"`
then answers. The collection keeps its name (`wikipedia_semantic_20261001`); only its state's `applied_snapshot`
moved. After the build that follows, the article store of the old snapshot is pruned.

**While it runs, `semantic` and `hybrid` answer 503** with `the semantic catch-up to snapshot <T> is in progress;
semantic and hybrid search come back when it finishes`, even if the keyword index is rolled back to the old snapshot
meanwhile: the collection then holds both months' text. `lexical` is untouched. `wiki-mirror status` shows the reason
in its Semantic index block. Health stays `ok`.

**Measured 2026-12-03 (November to December).** The apply ran at 900-980 passages/s written in its first minutes
(embedding wait 0 s, windows of 1,024 vectors), then 500-700 passages/s once Qdrant's optimizer began building graphs
alongside. Qdrant's telemetry over the run showed payload updates (`batch_update_points`, the "kept" passages) at
about 80% of the write time (434 ms on average per 256 operations), against 264 ms per 128-point upsert, with one
RocksDB thread at 100% CPU and the rest of the box about 85% idle; the build stage's scrolls averaged 713 ms, and the
build stage was busy about 45 s of every minute. Kept passages were about 76% of the points written. A local benchmark
(Qdrant 1.12.4, 5M points) showed that the cost is the number of operations, about 1 ms each: 256 single-point operations
242 ms, one operation on the same 256 points 4-5 ms. A rehearsal of the staged upgrade to Qdrant 1.20.3 (nine hops, all
lossless) gave no speed-up for this write pattern, so the upgrade is deferred to a later maintenance job, not done for
speed. The run was paused at 19:47 (page id 217,104, about 4% of the 770,646 listed pages) to change the write path
instead ([D16](DECISIONS.md#d16): kept payloads written by page, legacy points kept legacy, pages prepared on four
threads); it resumed from its checkpoint on that code.

**Measured 2026-12-03 to 2026-12-04, the resumed run on D16's code (23:11 to 01:18).** It wrote 1,470-1,660 passages/s,
against 500-980 before. Busy seconds per minute: build 10-18 s, write 37-40 s, embed wait 20-29 s. About 240 passages/s
were embedded, which is the embedding cluster's measured ceiling (the 2026-12-01 load test), so the cluster now paces
the run. Final: 41,848,746 points (2 more than the keyword index: two passages with no keyword terms still have text to
embed), 1,643,756 embedded, 296,058 moved, 5,870,172 kept, 65,623 deleted. Verify and settle followed, and then about 5
hours of vacuum with every point already indexed (below, [D17](DECISIONS.md#d17)).

**Interruptions.** A stop, a failure or a reboot resumes at the next `embed-now` (or the unit's own retry): the
checkpoint is the last window written, and a window repeated costs at most a few embeddings, never a wrong vector.
**Verify restarts from its first page every time**, on purpose: a write Qdrant acknowledged can be lost in a power
cut until it is flushed, and a verify that remembered how far it had read would accept pages whose writes were
lost. If a newer snapshot is served before a catch-up finishes, the next run plans again to that target and keeps
every page of the old list. After a reboot `embed-now --full` is forgotten (`/run` is empty): a plain run resumes an
unfinished full collection by itself.

**Refusals.** A refusal is **exit 2**: the unit does not retry it, the log and `systemctl status wiki-mirror-embed`
show the reason, and it changes nothing (a dry run prints it on your terminal). Each says what to do:

| The reason says | What it means and what to do |
|---|---|
| `<n> of the <m> articles of snapshot <A> were changed in text, renamed, added or removed by snapshot <T>, more than the 40% ...` | The safety valve. More than 40% of the articles changed: look for a parser or store change since the old snapshot before anything else. If the change is real and you want it, `wiki-mirror embed-now --full` builds a new collection on purpose (three days). There is no override flag. |
| `<n> of the <m> passages written so far by the catch-up of <name> needed an embedding (<p>%), more than the 60% that edits explain` | The embed trip: once 180,000 passages have been written, more than 60% of them needed an embedding (a month measures 20%), so the text is being cut or parsed differently than the old collection's was, though few hashes changed. The collection stays at the old snapshot and a rerun refuses at once. Find the cause, or `--full`. |
| `<name> holds <n> points but its state says <m>` | The base count does not match: the collection was changed or damaged after its run completed (Qdrant 1.12.4 gave deleted points back on a restart, 2026-12-04). A catch-up on top would carry the damage. Run `wiki-mirror embed-now --repair --dry-run` to see what is wrong, then `wiki-mirror embed-now --repair` to fix it in hours ([below](#a-point-count-that-differs-from-its-state)); `embed-now --full` (three days) only if the repair refuses. |
| `a repair of <name> is pending (it was started and not finished) ...` | A repair was stopped or failed part way, and the collection is not what its state says until it finishes. A catch-up refuses to build on it. Run `wiki-mirror embed-now --repair`: it resumes. |
| `a catch-up of <name> to snapshot <T> is pending ...` (from `--repair`) | The reverse: a repair sweeps the one snapshot the collection reflects, and a pending catch-up has made it two. Finish the catch-up first: `wiki-mirror embed-now`. |
| `the article store of snapshot <A> has <n> articles, but <name> was completed over <m> ...` (from `--repair`) | The store on the box is not the one the vectors were made from (a truncated or other month's store): sweeping it would delete every page it lacks. Nothing was written. Restore the right store, or `--full`. |
| `the repair of <name> has embedded <n> and deleted <m> points, more than the 500000 that damage explains ...` (from `--repair`) | The repair's trip: damage of a few thousand points is expected, so this many means the store is not the one the vectors reflect. What was written stays; a rerun refuses at once. Find the cause, or `--full`. |
| `a repair would write into a Qdrant that cannot keep it: Qdrant is '<v>', older than 1.12.5 ...` (or `a catch-up would ...`, or `... reports the version '<v>', which is not major.minor.patch`) | Qdrant 1.12.4 loses a delete or a write applied while a segment is optimized, so a repair or a catch-up written into it is exposed to the damage it repairs ([D18](DECISIONS.md#d18): upgrade before repairing). Nothing was written. Upgrade Qdrant ([Changing Qdrant's version](#changing-qdrants-version)), then run again; the catch-up that starts after a monthly build refuses the same way until then, and health says the semantic index is behind after two days. A `--dry-run` only warns and goes ahead. |
| `<name> holds <n> points after the repair swept every page twice, where the store of snapshot <A> gives <m>`, or `... held <m> points when the repair had swept it and <n> after waiting for them to reach the disk, twice` | The repair's endgame did not settle: a write did not take even on a second sweep, or Qdrant lost writes while the repair waited. The repair stays pending (a run resumes it). Look at `wiki-mirror logs qdrant` and the disk, then `embed-now --repair` again. |
| `the article store of snapshot <A>, which the semantic collection reflects, cannot be opened` | The store of the applied snapshot was deleted or is incomplete. It is required to tell what changed. Restore it (from a backup, if you made one: the reference box keeps a hard link of the October store for this) or `embed-now --full`. |
| `<name> reflects snapshot <A>, later than the <T> the keyword index serves` | The keyword index was rolled back past the semantic one. Wait for it to be rebuilt, or `embed-now --full` to build from the older one. |
| a message about the model, dimensions, chunker or text form differing | The configuration differs from the collection's. Put the settings back, or `embed-now --full` to build with the new ones (a new collection, three days, and about 85 GB more disk). |
| `<name> has no readable, complete state` / `no semantic collection to bring forward` | The state file is missing, unreadable or not complete (a full run that never finished). A plain `embed-now` resumes an unfinished full run; otherwise `--full`. |
| `<n> listed pages of <name> still do not match snapshot <T> after a repair (page ids ...)`, or `<name> holds <n> points after the whole change list was applied twice, where <m> are expected` | Verify failed twice: the collection did not take its writes even after a second try. The collection stays at the old snapshot. Look at `wiki-mirror logs qdrant` and the disk first; then run `embed-now` once more (it verifies from the start), or `--full`. |
| `--dry-run plans a catch-up, and a full embedding run is what would start here` | There is no semantic collection to bring forward, or an unfinished full run to resume; a dry run of that would be a run. Drop `--dry-run`. |

`embed-now --full` is the way out of every refusal, and it costs about three days (two of embedding, then the graph build); run it only when the reason says
the collection cannot be trusted, never to get past the valve of a change you have not looked at.

**After a catch-up**, remove any backup hard link you made of the old store (on the reference box,
`articles/enwiki_namespace_0_20261001.keep` under the data directory): it keeps that store's disk allocated after the
next build's prune deletes the store itself.

<a id="the-qdrant-memory-cap"></a>
**After a catch-up, Qdrant needs more cache than usual until its optimizer finishes.** The rewritten points sit in new
segments that Qdrant then indexes and merges, and meanwhile its anonymous memory stays high: about 16-17 GB after a
catch-up, against 7.5 GB at rest. Under a 24G cap that left about 7 GB of cache for every collection, Qdrant hit its
cap hundreds of times a second, and every search, keyword included, timed out at the API's 5 s with
`503 index_unavailable` (2026-11-29). Since 2026-12-04 ([D17](DECISIONS.md#d17)) Qdrant's unit has `MemoryMax=28G`
all month, so nothing has to be borrowed for a catch-up; the **build** unit lowers it to 24G at runtime for its own
run (its ExecStartPre, `systemctl set-property --runtime`, as root) and its last ExecStopPost puts 28G back on every
stop, success or not. The build is the one job whose budget needs 24G (Qdrant 24 + build 5 + API 1.5 + maintenance
0.25 + system about 1.25 on 32 GB). The embed unit does not touch the cap; during an embed run the caps sum to 33 GB
on a 32 GB box, an over-commit accepted in [D15](DECISIONS.md#d15) and [D17](DECISIONS.md#d17) because the process
uses a few hundred MB. A build that starts while an embed run holds the lock lowers the cap for the seconds before it
exits 1 and restores 28G, which is harmless at about 17 GB of anonymous memory. Check with
`grep '^anon ' /sys/fs/cgroup/system.slice/wiki-mirror-qdrant.service/memory.stat` and `max` in `memory.events` next to
it, and with `systemctl show -p MemoryMax wiki-mirror-qdrant.service`: it reads 28G (`30064771072`) between builds and
24G while one runs. **If it reads 24G with no build running**, a runtime override is left over (D15's embed unit set
24G on its stop, or a build's ExecStopPost failed): set it with `systemctl set-property --runtime
wiki-mirror-qdrant.service MemoryMax=28G`. After deploying D17 on a box that ran D15's unit, do this once; a reboot
and the next build's stop also restore 28G.

**A finished catch-up is not yet a ready semantic search.** Two stages follow it, measured after the first one:

1. **Indexing, about 2 hours.** The catch-up finished at 21:06 on 2026-11-29, but the collection stayed `yellow` until
   22:59: two new segments of 2,426,319 and 879,579 points had no HNSW graph yet, so every semantic or hybrid search
   scanned them in full and failed at the API's 5 s with `503`. Keyword search was unaffected (0.38 s). Search is ready
   when at most 50,000 points are left in unindexed (`plain`) segments, which `serving.py` reads from Qdrant's
   telemetry (below); `"status":"green"` in `curl -s localhost:6333/collections/<name>` is the stronger sign, and
   later.
2. **A cold cache, about a hundred searches.** Even green, a new question's first Qdrant search took 2.4 to 3.2 s
   (the same vector again, 0.012 s), because the rewritten segments' files were not in the page cache. A semantic
   search needs the binary copy (5.7 GB) and the HNSW graph (12 GB) at hand, and under the 24G cap of the time (28G since D17) only about 10 GB of
   cache is left beside Qdrant's own memory, so part of it is always read from disk. Fresh searches warmed to a 0.42 s
   median after about 90, and through the API new questions then took 0.43 to 0.54 s (semantic) and 0.63 to 0.71 s
   (hybrid), close to the half second measured cold before the catch-up ([API.md](API.md#performance-and-capacity)).
   Repeated questions take about 0.2 s.

The first stage is handled by the software, by the rule of [D17](DECISIONS.md#d17) (2026-12-04; it replaced
[D15](DECISIONS.md#d15)'s wait for `green`, which is gone: the catch-up process exits when verify and settle are done,
and releases the build lock). Serving pairs the semantic index when Qdrant reports the collection `green`, or, when it
is `yellow` or `grey`, when the points in `plain` (unindexed) segments, read from `GET /telemetry?details_level=3`, are
at most 50,000 (`_UNINDEXED_POINTS_LIMIT`). Qdrant leaves a segment plain below its `indexing_threshold` (20,000 KB,
about 10,000 float16 vectors of 1,024 dimensions), so a few small plain tails are normal at `green`; 50,000 allows about
five, a search scanning about 100 MB. A `red` collection is never paired. Until then `semantic` and `hybrid` answer
`503 semantic_unavailable` with `the semantic index is still being indexed (<n> passages not yet indexed); semantic and
hybrid search come back when they are`, or `Qdrant reports the semantic index <name> failed (status red); semantic and
hybrid search come back when it recovers`, and they pair by themselves on the first look after the rule holds. `status`
shows that reason.

**Why not wait for `green`: the vacuum (measured 2026-12-04).** The Nov to Dec catch-up's apply and verify took about 2
hours (23:11 to 01:18); every point was indexed within the hour. The collection then stayed `yellow` until about 06:20,
because the optimizer **vacuumed**: Qdrant rewrites a segment holding more than 20% deleted points and rebuilds its HNSW
graph, 34 to 77 minutes a segment, one at a time. A search does not wait on that, so semantic search was off for about 5
hours for no reason under the old rule. The collection's `indexed_vectors_count` is no guide here: it counts points the
vacuum has not yet removed (45,262,580 against 41,848,746 points). The deleted points came from the old catch-up
writing indexed payload keys, which makes Qdrant copy the whole point; D16's updates send only changed keys and are
applied in place, so the vacuum work should fall from about 19% to about 5% of the collection a month (a prediction
from Qdrant's source, to be measured on the January run). The second stage is not handled: the cache warm-up is not
built, so the first ~100 searches after the index is on take 2-3 s (under the 5 s limit); warm it with a few dozen
searches if their latency matters.

Qdrant's optimizer gets a CPU budget of 8 (`optimizer_cpu_budget` in `deploy/qdrant.yaml`, [D17](DECISIONS.md#d17)): a
job asks for `min(8, cores)` threads and is admitted only with at least half, so the budget admits **one job at a time
across the node**, which is also the memory guard for the lexical merges (12 would admit two, `0` three, the 2026-10-17
kill). One HNSW build now has 8 threads where it had 3: measured locally, one segment of 800,000 1,024-dimension float16
points took 210 s against 375 s (the graph phase 155 s against 325 s; a single-threaded copy phase of about 50 s is
fixed).

<a id="changing-qdrants-configuration"></a>
**Changing Qdrant's configuration (`/etc/wiki-mirror/qdrant.yaml`).** `install.sh` never overwrites an edited config,
and `--adopt-config` would replace `mirror.yaml` too, so a change to `deploy/qdrant.yaml` (the optimizer budget of 8
is the case now) reaches a box by hand: make a dated backup (`cp -p /etc/wiki-mirror/qdrant.yaml
/etc/wiki-mirror/qdrant.yaml.<date>`), edit the file to match the repository's, then `systemctl restart
wiki-mirror-qdrant`. **Keyword search is down while Qdrant loads** (minutes; do it between builds and runs), and the
maintenance job resumes a `grey` collection afterwards, within 15 minutes. Check with `wiki-mirror status`. Also set the
memory cap once if the box ran D15's unit ([above](#the-qdrant-memory-cap)).

<a id="changing-qdrants-version"></a>
**Changing Qdrant's version.** `install.sh` pins the version (1.12.6 since 2026-12-04, [D18](DECISIONS.md#d18)) but
`install_qdrant` never replaces another version it finds (it warns), so a box already running one is moved by hand.
The steps below are for a patch upgrade inside one minor version, as 1.12.4 to 1.12.6 was: the same storage format and
the same `qdrant-client`, rehearsed without loss on 2026-12-03. **Keyword search is down while Qdrant loads**, and the
API needs nothing from you: it waits for Qdrant.

1. Confirm nothing is writing: `systemctl is-active wiki-mirror-build wiki-mirror-embed` says `inactive` for both
   (`failed` after an old failure is fine; `activating` or `active` is not).
2. Confirm every collection is green and idle: `curl -s localhost:6333/collections/<name>` for each, with `status`
   `green` and `optimizer_status` `ok`. A collection that is still optimizing is better left to finish.
3. Download `qdrant-x86_64-unknown-linux-gnu.tar.gz` from
   `https://github.com/qdrant/qdrant/releases/download/v<version>/`, and check its `sha256sum` against `QDRANT_SHA256` in
   `deploy/install.sh` (the pin of that version). Do not install a file whose hash differs.
4. Keep the old binary and install the new: `cp -p /usr/local/bin/qdrant /usr/local/bin/qdrant-<old version>`, then
   unpack the tarball and put its `qdrant` at `/usr/local/bin/qdrant` with the owner and mode of the old one.
5. `systemctl restart wiki-mirror-qdrant`, then wait for `curl -sf localhost:6333/readyz`. On the reference box
   (2026-12-04, three collections of about 42 million points each) that took about 70 s.
6. Check `qdrant --version`, that every collection is `green` again, and the exact counts against the states (the
   maintenance job does the counts within 15 minutes, and health says `degraded` if one differs, [below](#a-point-count-that-differs-from-its-state)).
   To go back, put `qdrant-<old version>` back and restart.

A move to another minor version is a different, staged procedure (one minor at a time, and 1.16.x converts the
storage, which is a one-way step) that is not written down here yet; [D16](DECISIONS.md#d16) records the rehearsal.

**Disk.** The catch-up checks the free-disk floor plus 25 GB of room before it writes anything (the optimizer vacuums
the segments it rewrote, about 22% of the points a month before D16 and D17's in-place updates, one at a time). The collection grows temporarily and
settles as the vacuum finishes; watch `wiki-mirror status`.

### A point count that differs from its state

**What happened (2026-12-04).** After the November to December catch-up, Qdrant 1.12.4 was restarted gracefully, and
the semantic collection came back with 41,852,517 points where its state said 41,848,746: 3,771 more. Points the
catch-up had deleted were alive again, and 2,367 points that the catch-up had rewritten were gone, their older
copies back in their place. Nothing said so until the next catch-up would have refused at its base count
([above](#the-monthly-catch-up), `holds <n> points but its state says <m>`); the way out then was a full run of three
days.

**The cause is a Qdrant 1.12.4 bug, fixed in 1.12.5** (its release notes list the two fixes, pull requests #5573 and
#5585). A point deleted, written over, moved from or given a new payload while its segment is being optimized is
recorded in the new segment under the segment's own version, so the deletion mark is never flushed to disk; and the
write-ahead log is truncated, so a later restart does not replay it (the process does not flush at shutdown either).
At load, a deduplication that compared versions wrongly could then remove the *newest* copy of a point. The
segments at risk are the ones an optimization built while writes were still going, and that no write has touched
since; they stay at risk at every restart until they are rewritten. The points that come back have their old vector
and, most likely, **no payload at all** (the payload row is deleted durably, the mark is not), but their entry in the
`page_id` payload index. This reading comes from Qdrant's source, not from a reproduction.

**After a Qdrant restart (the rule while a box is on 1.12.4).** After any run that wrote to the semantic collection (a
catch-up, a repair), the next restart of Qdrant can lose marks, **the upgrade's own restart included**, because the
process that stops is still 1.12.4: run `wiki-mirror embed-now --repair --dry-run` after a restart that follows a write
run, and `--repair` if it finds anything (health checks the count anyway, below). The risk does not fade with time: a
segment built under writes stays at risk at every restart until something rewrites it. Qdrant 1.12.6
([D18](DECISIONS.md#d18); [Changing Qdrant's version](#changing-qdrants-version)) removes the cause; a collection
damaged beforehand is not healed by it, only by the repair. Upgrade before repairing: a repair on 1.12.4 writes while
the optimizer runs and would be exposed to the same bug at its next restart. D18 judges the 2026-12-04 box's own
upgrade restart safe, since the segments the vacuum built after the writes stopped carry no lost marks; the dry run
afterwards is how that is confirmed.

**How it shows.**

* **Health `degraded`** with `the semantic index holds <n> points but its state says <m>; run wiki-mirror embed-now
  --repair`, or `the keyword index holds <n> points but its state says <m>; it was damaged since it was built`. The
  [maintenance job](#what-each-run-does) counts the two served collections exactly (seconds: about 7 s for the
  semantic one) after every start of Qdrant and otherwise every 12 hours, never while a build or an embedding run holds
  the build lock, and records each count with the number the collection's state promised at that moment (`counts` in
  `state/maintenance.json`). Health compares and never counts. It ignores a count whose promise is no longer the
  state's (a catch-up or a repair finished since) and says nothing about the count while a catch-up or a repair is
  pending. So after a restart the reason appears within 15 minutes, and clears within 15 minutes of the repair
  finishing. A count that could not be taken is a [problem sentence](#the-problem-sentences).
* **Health `degraded`** with `a repair of the semantic index was started and has written nothing for <n> hours ...`:
  the one case the count check cannot see, a repair that was refused or killed and left pending (the state then
  promises no count). A running repair writes its state after every window, so two hours without a write means no run
  is carrying it on: run `wiki-mirror embed-now --repair` to resume it.
* **The next catch-up refuses** with the base-count message ([refusals](#the-monthly-catch-up)).

**The repair.** `embed --repair` brings the semantic collection back to exactly the points the article store of the
snapshot it reflects (`applied_snapshot`) gives, in place:

1. It reads every point of the collection **by point id**, in order, with no filter, and takes a point's page from its
   id (`page_id * 10000 + chunk`), never from its payload: a filter on the payload would find some of the points that
   came back and miss others. It sweeps the store's pages in page-id order alongside, a block of 512 pages and the
   points of their id range at a time, four blocks at once. Points of a page the store has no article for, whether
   between two store pages or above the last, are deleted; so is every id of a page that is not one of its passages.
2. A point is **kept only if its vector is provably made from the passage's text**: by its `embed_hash`, or, for a
   legacy point without one, by the rule of [D16](DECISIONS.md#d16) (so a clean legacy collection gets no write at all).
   Any other point on a passage id, one with an empty or foreign payload included, is overwritten: embedded again, or
   moved from a point of the same page that is provably right. A stale payload on a right vector is rewritten alone.
   Nothing else is written, and a page's upserts go before its deletes.
3. It is **checkpointed** after every window of pages, and every write is idempotent: a stop, a failure or a reboot
   resumes at the next `embed-now --repair`, at most a window back. While it is pending a catch-up refuses (the
   collection is not what its state says), and `--repair` refuses while a catch-up is pending.
4. It ends on **the exact count**: after the sweep the count must equal the passages of the whole store, then it waits
   60 s for the writes to reach the disk and counts again, as a catch-up does. A wrong count sweeps once more from the
   first page; a second wrong count refuses and stays pending. Then it records the new count in the state, and the
   catch-up's base check passes again.

It refuses, writing nothing, when the store on the box has a different number of articles (more than 1%) than the run
that completed the collection recorded, and it stops when it has embedded or deleted more than 500,000 points: both
mean the store is not the one the vectors were made from, and a repair from it would delete every page it lacks. The
way out of those is `--full`.

**Cost on the box (an estimate, not measured on the whole collection).** The repair reads every article of the store
and every point once, so it takes hours even when nothing is wrong, and the writes are only the damaged points
(thousands, seconds). Qdrant's share is the unfiltered scroll of about 49 million points (the 41.9 million, and up to
1,000 more per block of 512 pages, which a block's last request reads past its range) at about 15,000 points a second,
the rate the catch-up's verify read a filtered payload at (918,564 pages in 5 minutes, 2026-11-29): **about an hour**.
The other share is chunking and hashing 7.27 million articles in Python, about a millisecond each, held to one core by
the interpreter lock: **about two hours**. The two overlap, so expect **two to three hours** for a dry run and for a
repair of a collection with few errors, and the dry run's own duration tells you the repair's. Memory is a few hundred
MB. It holds the build lock, as every embedding run does, so the nightly update defers meanwhile, and it needs the
embedding server only for the points it must embed (a dry run needs no key). **A `--repair --dry-run` holds the lock for
those hours too**: the maintenance job defers its counts until it ends, and a build or an automatic start that fires
meanwhile exits 1 ("a build is already running"); the wrapper refuses to start it while the embedding unit or a build is
going, but nothing stops a timer from firing during it, so run it away from the monthly build. A repair that is
refused (the trip, a count that will not settle, a Qdrant that is too old) exits 2 and stays pending, and the unit keeps
`EMBED_ARGS=--repair` in `/run/wiki-mirror/embed.args` (a successful run removes it): running `embed-now --repair` again
resumes it, which is the right thing until it passes. Until it does, health says nothing of the count and, after two
hours without a write, says the repair has stopped ([API.md](API.md#get-v1wikihealth)).

**Procedure.**

```bash
# wiki-mirror embed-now --repair --dry-run     # foreground, as wikimirror-sync; hours; writes nothing
# wiki-mirror embed-now --repair               # in the background; follow it with: wiki-mirror logs embed
# wiki-mirror embed-now --repair --dry-run     # afterwards: nothing left to fix
```

The dry run prints one line of counts: `repair, dry run, nothing written: <n> pages swept, <n> disagree with the
store; would write embedded=<n> moved=<n> kept=<n> deleted=<n>; <N> points held now, <M> expected`, where `<N>` is the
exact count in Qdrant now and `<M>` is what the store says it should be, and a finished repair prints `repair done in
<s> s: ...; <N> points held now (<M> expected)` with `N` equal to `M`. The log carries a line a minute while it sweeps
(pages done, pages that needed work, the counters, the rate and the time left) and never a title or text. After the
repair, `wiki-mirror status` and health say `ok` within one maintenance run (15 minutes), and the next catch-up passes
its base check. Semantic and hybrid search are not unpaired while it runs, and a deleted or old text is never served
at any time: a hit whose page the store lacks, or whose `text_hash` is not the stored article's, is dropped (logged by
page id), and so is a resurrected point whose payload is empty or lacks `page_id`, `chunk` or `text_hash`
(`search.py`, `_hit_of`), with one warning per query that counts them (`passages dropped from the <mode> results for
want of a readable payload: <n>`). The query answers from the rest, in any mode, the keyword one included. (Before
2026-12-04's fix such a point ranked in a query's top passages failed it with `500 internal`.) What the damage does
cost is passages missing from semantic results, and that warning for as long as such points stay in the collection: the
repair deletes or overwrites them. The keyword index is unaffected.

**The keyword index** has no repair: it is only ever built whole. A keyword collection that holds another number than its
state says was damaged after its build; the next monthly build replaces it, and to replace it sooner use the recovery
of the failure-modes table (delete the served collection, then `wiki-mirror build-now`; keyword search is down until
the rebuild ends).

### What is not built yet

* **The catch-up's cache warm-up is not built.** The catch-up itself is unattended since 2026-12-03
  ([D15](DECISIONS.md#d15)): it starts after each successful build, and semantic search comes back by itself when
  nothing significant is left to index ([D17](DECISIONS.md#d17)). The first ~100 searches after that are still slow
  (2-3 s, above).
* **Hybrid search is not the default.** `semantic` and `hybrid` are opt-in modes of a search ([D10](DECISIONS.md#d10)):
  `lexical` stays the default until the golden set and the fusion-weight check have run on the full index. After each
  monthly build they answer `503 semantic_unavailable` until the catch-up above has run, because the semantic index is
  then of the month before.
* **Semantic search latency depends on the page cache.** Measured after the rebuild (over loopback, `limit` 10): about
  45 ms once cached, about half a second the first time a query touches the files, and seconds to tens of seconds
  right after a restart or with a cold cache. A first-time query reads about 290 MB from disk. The first lever, fewer
  and larger segments, was decided on 2026-10-23 ([D9](DECISIONS.md#d9)) and its effect is not yet recorded (the
  merge has finished, the collection has 10 segments); the others, none done yet, are listed in [D8](DECISIONS.md#d8).

## Turning on semantic and hybrid search

A search takes a `mode` ([API.md](API.md#post-v1wikisearch)): `lexical` (the default), `semantic` or `hybrid`. The last
two need the question embedded, and **the API process does that itself**, by calling the embedding server's
`/api/embed` ([D10](DECISIONS.md#d10)). So the API user, which is otherwise refused every connection that leaves the
box, is admitted to the embedding server's address and port and to nothing else, and it holds a key for that server
that is its own. `lexical` does not notice any of this. Turning the other two on is a security change you make on
purpose, in five steps; [SECURITY.md](../SECURITY.md) says what it costs.

**Before you start**, the semantic index must be complete (`wiki-mirror status`, Semantic index: `embedding run
complete`), and `embedding_url` in `mirror.yaml` and the pair `EMBEDDING_HOST` / `EMBEDDING_PORT` in `site.env` must
be set as for the embedding run ([The embedding server](#the-embedding-server)). With Ollama on this box
(`embedding_url: http://127.0.0.1:11434`) loopback is already admitted to every user but the image fetcher, so there is no firewall step
and no key: skip steps 1 to 3.

1. **Create a key of its own for the API on the embedding server.** Make it a second key, named so you can tell it
   apart (for example `wiki-mirror-api`), and not the one in `embedding.env`. The bulk run and the API are different
   processes with different exposure (the API is what the LAN talks to), so each gets its own key and either can be
   rotated or revoked without stopping the other. Allow it to call `/api/embed` and nothing else if your server can
   say so. A server with no authentication (a bare Ollama node) has no keys: skip this step and the next.
2. **Put the key in `mirror.env`**, the API unit's `EnvironmentFile`. In a root shell, so the key never reaches a
   command line or a log:
   ```bash
   # read -r -s -p 'Embedding key for the API: ' k; echo
   # ( umask 077; printf 'EMBEDDING_API_KEY=%s\n' "$k" >> /etc/wiki-mirror/mirror.env ); unset k
   # stat -c '%U:%G %a' /etc/wiki-mirror/mirror.env      # must read root:root 600
   ```
   It is appended, never overwritten: the file holds the primary API key too. If it already has an
   `EMBEDDING_API_KEY` line, edit that line instead of adding a second. The file stays root:root 0600: systemd reads it
   as root before it drops to `wikimirror`, so the service user cannot open it from disk. The API sends the key as a
   bearer header to `embedding_url` and nowhere else, and it is never in a setting, a log, an error or a reply.
3. **Apply the firewall.** Check that `embedding_url` holds the same IPv4 address and port as `EMBEDDING_HOST` and
   `EMBEDDING_PORT`, as an address and not a name: the API user is refused DNS too, so a name cannot be looked up.
   Then render and apply the ruleset, because `wiki-mirror update` reports a changed firewall but never applies one:
   ```bash
   # /opt/wiki-mirror/deploy/install.sh --dry-run
   # /opt/wiki-mirror/deploy/install.sh
   # /opt/wiki-mirror/deploy/install.sh --show-firewall | grep 'skuid "wikimirror" '    # the API's one rule
   ```
   The last command prints `meta skuid "wikimirror" ip daddr $EMBEDDING_V4 tcp dport $EMBEDDING_PORT accept` (the
   defines above it hold your address and port). If it prints nothing, `site.env` has no embedding pair. The installer
   prints one line, and still succeeds, when `site.env` names an embedding server and `mirror.yaml` an
   `embedding_url` but `mirror.env` has no `EMBEDDING_API_KEY` line; with a server that wants no key, ignore it. It
   never writes, rewrites or prints that line, and keeps `mirror.env` root:root 0600.
4. **Restart the API**, which reads its environment at start: `systemctl restart wiki-mirror`.
5. **Check it.**
   ```bash
   # wiki-mirror search --mode semantic "who proved that there are infinitely many primes"
   # wiki-mirror search --mode hybrid "Albert Einstein"
   # wiki-mirror status          # Semantic index: "search modes: lexical, semantic, hybrid"; service_refused still 0
   ```
   The searches print `mode semantic` and `mode hybrid` with their results. The score on each result is its mode's
   own (a keyword score, a similarity, a fused rank sum of about 0.03) and is not comparable across modes. If a
   search prints `error: semantic_unavailable: <reason>` instead, the reason says what is missing: see [the table
   below](#when-a-search-says-semantic_unavailable).

**Optional: `query_embedding_headers`** in `mirror.yaml` adds request headers to the API's question embeddings only.
It is separate from `embedding_headers` because that one often lowers the bulk run's priority at the server (for
example `X-Priority: 3`), which a person waiting on a search should not get. Leave it empty unless the server has a
priority you want for searches. `Authorization` is refused there; the key comes from the environment.

**Rotating or revoking the key.** Rotate: create a new key on the server, edit the line in `mirror.env`,
`systemctl restart wiki-mirror`, then revoke the old one on the server. Revoke without replacing: delete it on the
server; `semantic` and `hybrid` then answer that the server refused the key, and `lexical` carries on. **Taking the API's
access away again:** remove the `EMBEDDING_HOST` / `EMBEDDING_PORT` pair from `site.env` and run `install.sh`. Both
embedding rules go (the build user's too, so `embed-now` stops working until you put the pair back), the API user is
refused everything again, and `semantic` and `hybrid` answer that the server could not be reached.

### When a search says `semantic_unavailable`

A `semantic` or `hybrid` search that cannot be served is `503 semantic_unavailable` with its reason in `detail`, and
`wiki-mirror search` prints it as `error: semantic_unavailable: <reason>`. It is never answered with keyword results
under another mode's name. `lexical` keeps working through all of these. The reasons, in the order the service checks
them:

| The reason says | What it means and what to do |
|---|---|
| `there is no semantic index yet (the alias wikipedia_semantic does not exist; ...)` | No embedding run has finished. `wiki-mirror embed-now` ([above](#the-semantic-index-w2-the-first-embedding-run)). |
| `the semantic index <name> has no readable state (...)` | `state/index_semantic_<born>.json` is missing or unreadable. See the failure-modes row for "has no usable state". |
| `the semantic index <name> is still being built (its embedding run is not done)` | Wait for the run: `wiki-mirror logs embed`. |
| `the semantic catch-up to snapshot <T> is in progress; semantic and hybrid search come back when it finishes` | A catch-up is pending in the collection ([the monthly catch-up](#the-monthly-catch-up)): some points already hold the new month's text, so it is not served even if the keyword index is rolled back to the old snapshot. Follow it with `wiki-mirror logs embed`; if no run is going, `wiki-mirror embed-now` resumes it. Use `lexical` meanwhile. |
| `the semantic index is of snapshot <A>, the articles served are of <B>; the semantic catch-up brings it up to date` | The intended state after each monthly build until the catch-up has run ([the monthly catch-up](#the-monthly-catch-up)), which starts by itself after a successful build. Nothing is wrong for the first hours; if the unit did not start or stopped (`systemctl status wiki-mirror-embed`), run `wiki-mirror embed-now --dry-run`, then `wiki-mirror embed-now`. After 2 days health says `degraded`. Use `lexical` meanwhile. |
| `the semantic index is still being indexed (<n> passages not yet indexed); semantic and hybrid search come back when they are` | The catch-up is done but Qdrant's optimizer has not yet built the vector index of the rewritten segments: more than 50,000 points are still in unindexed segments (about 1 to 2 hours after a catch-up; [D17](DECISIONS.md#d17)). Nothing to do: the index pairs by itself on the first look after that falls to 50,000 or fewer, even while the collection is still `yellow` (the vacuum can take 5 more hours). Use `lexical` meanwhile. If `<n>` does not fall for hours, see `wiki-mirror logs qdrant`. |
| `Qdrant reports the semantic index <name> failed (status red); semantic and hybrid search come back when it recovers` | The optimizer failed on the semantic collection. `wiki-mirror logs qdrant` has the cause (disk full and out-of-memory are the usual ones); fix it and the next look pairs it. The maintenance job reports the collection's status too. |
| `the semantic index <name> was built with a different chunker than this code's, ...` | The code that cuts passages changed since the embedding run. Its passage numbers no longer line up, so it is refused. A catch-up refuses here too (the chunker is part of what it checks); `embed-now --full` starts a new full collection (about three days). |
| `the embedding server is not configured (embedding_url in mirror.yaml)` | Set `embedding_url`, then `systemctl restart wiki-mirror`. |
| `EMBEDDING_API_KEY holds a character that is not printable ASCII, so it cannot be sent; fix it in the API's mirror.env` | The key in `mirror.env` has a non-ASCII character (often a pasted smart quote or a stray byte), which an HTTP header cannot carry. Re-type the line, then `systemctl restart wiki-mirror`. The message never shows the character. |
| `the semantic index has not been checked for this snapshot yet; try again shortly` | The service swapped snapshots a moment ago. Ask again. |
| `the embedding server is busy with other searches; try again` | Four semantic or hybrid searches are already waiting on the embedding server, the most the API allows at once (it keeps the rest of its threads for keyword search and health). Ask again. If it persists the server is slow: see the timeout row. |
| `the embedding server failed 3 times in a row; semantic search pauses for 30 s, <N> s left` | Three searches in a row timed out or could not reach the server, so semantic search pauses to spare the API's threads. After 30 s one search is let through to test the server: if it works, the pause ends; if not, it starts again. The cause is in the two rows below. `lexical` is unaffected. |
| `the embedding server could not be reached` | Refused, reset, or the name did not resolve. First `nft list counters`: if `service_refused` rises, the API tried a destination the firewall refuses, and the Proxmox host's `journalctl -k \| grep service-refused` names it; if it is not the embedding server's address and port, `embedding_url` holds a name or another port. Then `install.sh --show-firewall \| grep 'skuid "wikimirror" '` should print the rule (nothing means no pair in `site.env`, or `install.sh` was not run again). Last, the server itself: is it up, and does it listen on that port? |
| `the embedding server did not answer within 15 s` (or `within 3 s`, when even the connection was not made) | The server is busy or its model is loading (a cold load took about 1.5 s on the reference box); the 3 s form is a host that is down or not accepting connections. There are no retries, by design: ask again. If it persists the server is overloaded or down. |
| `the embedding server refused the key (check EMBEDDING_API_KEY in the API's mirror.env)` | A 401 or 403. The key is wrong, revoked, or missing for a server that now wants one (steps 1 and 2), or the unit was not restarted after the edit. The message never holds the key. |
| `the embedding server answered <status>` | Another HTTP status. A 404 is usually the model: the question is embedded with the model the semantic index recorded (`bge-m3`), and that model must be on the server. A 5xx is the server's own trouble. |
| `the embedding server answered something that is not JSON`, `... something that cannot be decoded` (a compressed reply that does not decompress), `... returned N vectors for 1 inputs`, `... a vector that is not 1024 numbers long`, `... a vector with a non-finite or other non-number at position <i>` | The server is not Ollama-compatible, answers for another model, or is behind a front end that mangles the reply. The check in [Before the first run](#before-the-first-run) (a two-text request) shows the shape. |

The service logs each one as `semantic_unavailable` with the request id, the client, the mode and a short kind
(`unpaired`, `not_configured`, `busy`, `breaker_open`, `timeout`, `unreachable`, `rejected`, `status`, `bad_reply`),
never the question or a key. When the service cannot even judge the semantic index (Qdrant or the state file failing),
it logs a warning, `the semantic index could not be judged (<ExceptionType>)`, once per kind of fault.

## The maintenance job

`wiki-mirror-maintain.timer` runs `python -m wiki_mirror maintain` (through the oneshot
`wiki-mirror-maintain.service`) 5 minutes after boot and then every 15 minutes, as `wikimirror-sync`. It exists
because of the incident of 2026-10-23, when Qdrant was killed for memory, systemd restarted it six seconds later, and
the semantic collection then sat paused with nobody told ([D8](DECISIONS.md#d8)). The service has `MemoryMax=256M`,
no `Restart=` (the timer is the retry), and is ordered after Qdrant but does not require it, so a run still happens
and records the fact when Qdrant is down. It is safe on every box. A run takes seconds, or a minute or two when it
counts or deletes; the unit's limit is 10 minutes (`TimeoutStartSec`).

### What each run does

1. Reads Qdrant's systemd unit (`systemctl show`: whether it is installed and running, how
   many times systemd restarted it after a failure, when the running process started) and its memory (`anon` in the
   unit's `memory.stat`, and `memory.max`, its cap).
2. **Marks a killed build `failed`.** A build that dies from a signal (the out-of-memory killer, a power cut) never
   writes its own failure, so `state/build.json` would say `downloading`, `parsing` or `indexing` for ever. When it
   says one of those, the job tries the build lock without waiting: held means a build or an embedding run is really
   going; free means none is, and the job rewrites the state as `failed` ("the build was interrupted during ..."),
   keeping its counts, while still holding the lock. Health then says "the last build failed" and `wiki-mirror
   status` shows the build line red. The next start resumes from the checkpoints as after any failure. In any other
   phase the job only reads the file and never touches the lock. This step exists because of
   [the incident of 2026-11-02](#the-monthly-build).
3. Lists the mirror's collections in Qdrant (`wikipedia_lexical_*`, `wikipedia_semantic_*`).
4. **Resumes** a collection whose status is `grey`, unless it is held ([below](#the-crash-loop-guard)). Qdrant 1.12
   does not restart pending optimizations after it restarts until some update operation arrives; the job sends the
   empty update that starts them (`PATCH /collections/<name>` with `{"optimizers_config": {}}`).
5. **Reconciles** the semantic collection behind the `wikipedia_semantic` alias with the code: the graph's `m`,
   `ef_construct` and `on_disk`, the binary copy's `always_ram`, the optimizer thread count and the segment size cap
   must equal the constants `SEMANTIC_HNSW`, `SEMANTIC_QUANTIZATION`, `SEMANTIC_OPTIMIZATION_THREADS` and
   `SEMANTIC_MAX_SEGMENT_KB` in `src/wiki_mirror/embed.py`. Only the parts that differ are sent, in one update.
6. **Counts** the keyword and the semantic collection the aliases point at, exactly, when that is due: more than 12
   hours since the last count, Qdrant started since it (its systemd invocation changed), the collection's state
   promising another number (a catch-up, a repair or a build finished), or no count yet. Each count is recorded
   beside the number the state promised at that moment (`counts` in the record), and health compares the two
   ([A point count that differs from its state](#a-point-count-that-differs-from-its-state)). It counts only while
   the build lock is free and no catch-up or repair is pending, and throws a count away if the lock was taken or the
   promise changed while it was being made; a count it cannot take is a problem sentence and is tried again next run.
   An exact count of 41.8 million points takes seconds, so a due count adds under a minute to a run.
7. **Deletes the keyword rollback copy** 48 hours after a new keyword index started serving
   ([D23](DECISIONS.md#d23)). A swap keeps the collection it replaced as the way back, and loaded it takes memory the
   semantic index needs. The job deletes the `wikipedia_lexical_*` collections born before the one the alias names,
   only when all of this holds: `state/build.json` has said `serving` for that collection's snapshot for 48 hours;
   this run found that collection neither `red` nor `unknown`, the API can serve it, and a count of it that is not due
   again equals what its state promises; and the build lock is free. It holds the lock while it deletes, about half a
   minute once a month (a build that starts then exits 1 and is retried an hour later). Anything else keeps them,
   including a later-born collection (the half-built work of a failed build) and an alias pointed back at an older one
   by hand ([going back](#going-back-to-the-previous-keyword-index)). The catch-up after a build and the pages pass
   hold the lock, so the deletion can come later. The action is recorded as `deleted_rollback_copy` and logged as
   `rollback_copy_deleted`; the article store and index state of that snapshot stay until the next swap.
8. Writes the record, `state/maintenance.json`, which `/v1/wiki/health` and `wiki-mirror status` show
   ([API.md](API.md#get-v1wikihealth)).

It never starts or retries an embedding run, a build or an update (marking a killed build `failed` changes only
its state file), and it leaves the keyword collection's settings
and every segment size except the semantic collection's cap alone. The only collection it ever deletes is the
keyword rollback copy of step 7. Nothing pushes a notification; health and
`wiki-mirror status` are where a problem shows, and a monitor that polls health sees it ([Alerts](#alerts)).

On a box whose semantic collection already has the settings the code names, the first run finds them equal and does
nothing. A box built under the earlier 1 GB cap does not: its first run after the update to [D9](DECISIONS.md#d9)
finds the segment cap different and starts the merge ([below](#the-merge-of-the-semantic-segments)).

### Going back to the previous keyword index

For 48 hours after a swap the replaced collection is still loaded (step 7 of [a run](#what-each-run-does)). To serve
it again, list the collections, then move the alias to the older one in one atomic call, the same one a build's swap
sends:

```bash
curl -s http://127.0.0.1:6333/collections
runuser -u wikimirror-sync -- curl -X POST http://127.0.0.1:6333/collections/aliases -H 'Content-Type: application/json' -d '{"actions":[{"delete_alias":{"alias_name":"wikipedia_lexical"}},{"create_alias":{"collection_name":"wikipedia_lexical_<born>","alias_name":"wikipedia_lexical"}}]}'
```

The API follows the alias within 30 seconds. Semantic and hybrid search answer `semantic_unavailable` while the
semantic index reflects a newer snapshot than the one served. The maintenance job deletes nothing while the alias names
the older collection, and the next build of a later snapshot deletes the newer one, which is then not serving. A build
run while Enterprise still offers the newer snapshot moves the alias forward to it again instead, since that collection
is finished.

Pointing the alias forward again does not restart the 48 hours: they count from the index stage's last `serving`
write, so after more than 48 hours the older collection is deleted within 15 minutes. To start them again, run the
index stage on the newest snapshot, which also moves the alias forward:
`runuser -u wikimirror-sync -- /opt/wiki-mirror/.venv/bin/python -I -m wiki_mirror index`. It indexes the newest
article store, so run it only while that store is the one the newer collection was built from: a newer, unindexed store
would start a build of many hours.

**After the 48 hours** the way back from a bad keyword index is a new build: the next monthly one, or
`wiki-mirror build-now`. `build-now` builds a new collection when Enterprise has a newer snapshot. For the snapshot
already serving it keeps the finished collection as it is; to build that one again, first delete the collection
(`curl -X DELETE http://127.0.0.1:6333/collections/wikipedia_lexical_<born>`; keyword search is down until the build
ends).

### The crash-loop guard

Qdrant leaves a collection `grey` after a restart on purpose, so that an optimization that just ran it out of memory
does not start again by itself and kill it again. Resuming every `grey` collection on every run would turn one such
optimization into a kill every 15 minutes, and every kill takes keyword search down. So the job resumes carefully.

The guard keeps no state of its own. It reads systemd's `NRestarts`: the number of times systemd restarted Qdrant
after a failure since Qdrant was last started by hand. That number survives everything that can happen to the job (a
lost or damaged record, a run killed by its timeout, an update that timed out but was applied), which a record the job
keeps of its own work would not.

A `grey` collection is resumed by itself only while `NRestarts` is **at most 1**. Otherwise it is **held**: neither
resumed nor given a settings update. Its `held` field says why, a problem sentence says it too, and health turns
`degraded`. The reasons, checked in this order:

1. The restart count cannot be read: Qdrant's unit could not be read, it is not installed, or systemd gave no count.
   `held` ends with the command to resume by hand. The hold lifts when the count can be read.
2. The count is 2 or more. `held` ends with the command to resume by hand. Fix the cause (the memory cap, the disk),
   then resume it with that command, which `wiki-mirror status` shows, or start Qdrant by hand, which resets the
   count.
3. Qdrant's anonymous memory is above 90% of its cap. The 90% is a judgment, the same line health uses for "close to
   being killed", not a measured value.
4. Free disk is under `min_free_disk_gb`, or the disk could not be checked.

Holds 3 and 4 are checked on every run and lift by themselves when the condition clears.

The bound: at most two crashes follow a start by hand before the job stops. A first crash the job did not cause is
resumed once; if that resume kills Qdrant, the count is 2 and the collection is held. After a clean start (a reboot, a
start by hand: count 0), a resume that kills Qdrant is retried once more, then held.

A start by hand, `systemctl reset-failed` and a reboot reset the count and give the job its allowance again. That is
deliberate: the operator has looked. The accepted cost is that a second crash holds the collection even when the job
did not cause it; two crashes since the last start by hand are worth a person's look. A box whose Qdrant unit already
shows `NRestarts` of 2 or more (check with `systemctl show wiki-mirror-qdrant -p NRestarts`) holds its `grey`
collections until someone resumes them by hand or starts Qdrant by hand.

A run in which Qdrant does not answer records `collections: []`, and a collection Qdrant will not describe (other than
"it is gone") appears only as a problem. Nothing is carried over from the previous record.

### When a settings change waits

A change to where the graph or the binary copy lives makes Qdrant rebuild every segment's graph in the background:
hours of background work on about 41.8M passages, mostly disk reads and writes, with the keyword index still serving and no
embeddings redone. A change of the segment size cap is a rebuild too, because the merges it sets off rewrite every
segment (a change of the thread count alone does not rebuild). So the job applies a settings change only
when all of these hold, and otherwise leaves it and says why in the record, trying again 15 minutes later:

* the collection's embedding run is complete (the embed stage keeps HNSW off while it loads, on purpose);
* the collection is not `red` (a settings change would hide why it failed);
* no build or embedding run holds the build lock. For a settings change the job only probes it, never holds it: a build starting
  while the job held it would exit 1 and wait an hour for its retry;
* for a change that rebuilds (the graph's `m`, `ef_construct` or `on_disk`, the quantization, or the segment size
  cap): the restart count can be read and is at most 1 (the first two reasons for a hold, above), Qdrant holds no more
  than 90% of its memory cap, and free disk is at least `min_free_disk_gb` **plus 25 GB of room**, because a rebuild
  writes whole segments before it deletes the old ones. The 25 GB is reserved for two merges (`SEMANTIC_OPTIMIZATION_THREADS`; the
  node runs one at a time, [D17](DECISIONS.md#d17), so it is an upper bound) times the 10 GB cap (10,000,000 KB of 1024 bytes) times 1.27 (a segment is about 1.27 times its cap on disk), which
  is 24.2 GB, rounded up; with the default floor that is 45 GB free. The problem sentence names both: `not enough
  free disk to create the rewritten segments of <name>: <N> GB free under <path>, it needs 25 GB of room for itself
  above the floor of 20 GB (min_free_disk_gb), 45 GB in all`. A floor of `0` turns the whole check off, room included.

A change that does not rebuild (only the optimizer thread count) waits until the collection is `green`, because any
collection update makes Qdrant stop the optimizations in flight, which would throw away the segment being rebuilt. A
`grey` collection has nothing in flight and is changed at once, unless it is held (a held collection gets no settings
update). Where the collection is not `grey`, the change cannot cause an out-of-memory kill, so it ignores the restart
count and the disk room. If a settings update on a `grey` collection fails, the plain
resume follows in the same run.

### The merge of the semantic segments

The semantic collection was built in 85 segments of about 1 GB, and a search walks and rescores every one of them.
[D9](DECISIONS.md#d9) raised the cap to 10 GB (`SEMANTIC_MAX_SEGMENT_KB`), so that Qdrant merges them into about 10 or
11. What an operator sees on a box that has the 85:

* On the first maintenance run after the code update that carries the change, an `applied_settings` action in
  `wiki-mirror status` (Maintenance: last action) and the journal, with the change text `segment size cap: 1000000 KB
  -> 10000000 KB` (a collection with no cap set reads `segment size cap: Qdrant's default -> 10000000 KB`), and a
  warning in the journal that a storage change starts a background rebuild of every segment. If the collection was
  `grey` the action says so, and the update also resumed it.
* Or, instead, a problem sentence `settings not changed yet: <why>` while the job waits: for the disk room above, for
  memory, for the restart count, for the build lock or for a finished embedding run. Free the disk it names, or wait.
* While the merge runs, the collection is `yellow`, and `wiki-mirror status` (Semantic index) reads `building its
  search graph (N of M indexed)`. Hours: the 85-segment build took 5 h 42 min and was limited by disk. Search keeps
  answering throughout. The segment count (`segments` in the `semantic` object of `/v1/wiki/health`, or
  `curl -s localhost:6333/collections/wikipedia_semantic`) falls toward about 10. Free disk falls by up to 25 GB while it runs, and comes back when the old segments are deleted.
  Qdrant's pinned memory rises by about 2.5 GB (two graph builds on the heap).
* The job sends nothing more while it runs: the live cap now equals the code's, and the later runs find nothing to
  change. A restart of Qdrant in the middle leaves the collection `grey`, and the [crash-loop
  guard](#the-crash-loop-guard) decides about the resume as for any other.
* When the collection is `green` again and the segment count has stopped falling, it is finished (the effect on
  search is not yet recorded; the plan is in D9). Nothing about the merge needs an operator.

### The problem sentences

A run with problems still exits 0 and writes its record. Each problem is one line in `wiki-mirror status`
(Maintenance section) and in the journal (`wiki-mirror logs maintain`); health shows the record as `maintenance`.

| Problem | What it means and what to do |
|---|---|
| `Qdrant did not answer: <ErrorType>` | The job could not list the collections. `systemctl status wiki-mirror-qdrant` and `wiki-mirror logs qdrant`. If Qdrant is still loading after a restart, it clears by itself on a later run. |
| `could not read Qdrant's unit: <why>` | `systemctl` is missing, slow or failing, or its reply had no `LoadState`. The rest of the record is still written, crashes and memory are not watched, and health is `degraded`. A `grey` collection is held until the unit can be read, because the restart count is unknown. |
| `Qdrant's unit wiki-mirror-qdrant.service is not installed` | The unit file is missing. Run `/opt/wiki-mirror/deploy/install.sh`. Health is `degraded` (`Qdrant's unit is not installed, so the maintenance job does not watch crashes and memory`), and a `grey` collection is held. |
| `Qdrant's unit is not running (ActiveState=<state>)` | Qdrant is stopped or failed. `systemctl start wiki-mirror-qdrant`, then `wiki-mirror logs qdrant` for why it stopped. |
| `could not read Qdrant's memory: <why>` | The cgroup files could not be read (`memory.stat`, `memory.max`, or the unit's cgroup path). Health cannot judge the memory share until this clears. |
| `<name>: Qdrant would not describe it (<ErrorType>)` | The collection was listed but could not be read. The collection is left out of the record's `collections`; this sentence is all the record says about it. Look at `wiki-mirror logs qdrant`. |
| `<name> is held: <unreadable>, so a crash loop cannot be ruled out; it is not resumed by itself until the count can be read` | The first reason of [the crash-loop guard](#the-crash-loop-guard). `<unreadable>` is `Qdrant's unit could not be read`, `Qdrant's unit wiki-mirror-qdrant.service is not installed` or `systemd did not report Qdrant's restart count`. Clears on the first run that can read the count. If Qdrant is healthy, `held` ends with the command to resume by hand. |
| `<name> is held: Qdrant has restarted itself after a failure <N> times since it was last started by hand (the last at <time>); resuming it may be what kills Qdrant again, so it is not resumed by itself` | The count is 2 or more. Find why Qdrant died (`wiki-mirror logs qdrant`; the memory cap and the disk are the usual causes), fix it, then resume by hand with the command at the end of the `held` text (`wiki-mirror status` shows it), or start Qdrant by hand, which resets the count. |
| `<name> is held: Qdrant holds <N>% of its memory cap; resuming would risk another out-of-memory kill` | Clears by itself when memory falls to 90% or less. If it persists, the cap is too small for the collection's layout. |
| `<name> is held: <disk sentence>` | Free disk is under `min_free_disk_gb`, or `the free disk space could not be checked (<ErrorType>)`. Free space; it clears by itself. (A resume asks for the floor only; the room a rebuild needs above it is in the `settings not changed yet` row below.) |
| `an error while deleting the previous keyword collection (<error type>); what is still there is tried again next run` | Step 7 of [a run](#what-each-run-does): Qdrant did not take a delete, or did not answer in time. Whatever had already gone is recorded as an action. Nothing to do for one run; if it repeats, check `wiki-mirror logs qdrant`. While the collection is loaded, semantic search is slower ([D23](DECISIONS.md#d23)). |
| `could not delete the previous keyword collection: the build lock could not be opened (<error type>)` | The lock file in the data directory cannot be opened by `wikimirror-sync`; check its owner and the directory's. |
| `keeping the older keyword collection: <name>: <why>` | The serving collection `<name>` is `red` or of unknown status, holds another number of points than its state says, or the API may not be able to serve it, so its way back is kept. Fix the serving index first ([a point count that differs](#a-point-count-that-differs-from-its-state), `wiki-mirror logs qdrant`), or [go back](#going-back-to-the-previous-keyword-index) while you do. |
| `<name> is still paused after a resume at <time>` | The collection was `grey`, the job resumed it, and it is `grey` again. The resume did not take: check `wiki-mirror logs qdrant` and `curl -s localhost:6333/collections/<name>` for `optimizer_status`. If Qdrant itself needs a restart, `systemctl restart wiki-mirror-qdrant`; the next run resumes the collection again. |
| `<name>: optimizer failed: <text>` (or `status is red, and Qdrant gave no optimizer error`) | Qdrant's optimizer stopped with an error. The job does not touch a red collection's settings. Read the text and `wiki-mirror logs qdrant` (a full disk and an out-of-memory kill are the usual causes); fix the cause, then a restart of Qdrant, and the job resumes it. |
| `<name>: settings not changed yet: <why>; they differ from the code's: <changes>` | A settings change is waiting (previous section); `<why>` says for what: the embedding run is not finished, the collection is red, the build lock is held, free disk is under the floor (or, for a rebuild, under the floor plus the 25 GB of room: `it needs 25 GB of room for itself above the floor of 20 GB (min_free_disk_gb), 45 GB in all`), `Qdrant holds <N>% of its memory cap and a rebuild would risk an out-of-memory kill`, the restart count cannot be read (`<unreadable>, so a crash loop cannot be ruled out`), `Qdrant has restarted itself after a failure <N> times since it was last started by hand, and a rebuild may be what kills it; it is tried again after a person has looked and started Qdrant by hand`, or `it waits for green (it is <status>): any collection update stops the optimizations in flight, which would throw away the segment being rebuilt`. Nothing to do unless it persists with a run that has finished: then the reason is the one to fix. |
| `<name>: could not resume: <ErrorType>` / `<name>: could not apply settings: <ErrorType>` | Qdrant refused the update or did not answer it. The update is repeated 15 minutes later; if it keeps failing, `wiki-mirror logs qdrant`. |
| `<name>: could not count its points exactly (<ErrorType>)` | The exact count of a served collection failed (Qdrant busy or down). The previous count, if any, stays in the record and the count is tried again next run. Without a current count health cannot say whether the collection holds what its state promises ([A point count that differs from its state](#a-point-count-that-differs-from-its-state)). |

### Exit codes

0: the record was written, whether or not it holds problems. 1: the record could not be written (the state
directory is full or not writable) or the run raised; systemd shows the unit failed and the next run is the retry.
The job checks that it can write the record before it sends anything to Qdrant, because a run that cannot report must
not act: a run that exits 1 for this reason has changed nothing. The record is flushed to disk before it replaces the
old one.
2: a configuration error (the next run, 15 minutes later, hits it again until it is fixed).

### Following it

```bash
# wiki-mirror logs maintain           # the journal of the job: one line per run, one per action and problem
# systemctl start wiki-mirror-maintain  # a run now, instead of waiting for the timer
# systemctl list-timers wiki-mirror-maintain
```

`wiki-mirror status` shows the last run and its age, Qdrant's restarts after a failure and the latest, its memory
against its cap, the last action and each problem. It adds `the Qdrant unit could not be read` (in red, distinct from
`the Qdrant unit is not installed`) and `<name> is held: <reason>` (in red).
`/v1/wiki/health` turns `degraded` when the record is more than 60 minutes old (four missed runs: the timer is off or
the job is failing), when Qdrant was restarted after a failure within the last 24 hours, when Qdrant's anonymous
memory is above 90% of its cap, when a collection is held, and when the job could not read Qdrant's unit or
found it not installed ([API.md](API.md#get-v1wikihealth)). Health's "restarted after a failure within 24 hours" has two
blind spots: `systemctl reset-failed`, and a restart by hand during systemd's wait before an automatic restart. The
crash-loop guard does not depend on it.

### Enabling it

`install.sh` installs both units and enables the timer on every box. A box that updates itself
(`wiki-mirror-update.timer`) receives the units from `update.sh` but not the enabling, so once:

```bash
# systemctl enable --now wiki-mirror-maintain.timer
```

Until then `wiki-mirror status` warns "no maintenance record - enable the timer once", and health has
`maintenance: null` without being `degraded` for it.

### Changing the layout

The code is the truth for the semantic collection's settings. A setting changed by hand (a `PATCH` on the
collection) is put back within 15 minutes. To change the layout, change the constants in `embed.py` and ship the
change: the job applies it to the live collection once it may (above), and a collection `embed` creates later starts
with the same constants. Remember what it costs: a change to the graph or to where the binary copy lives is a
rebuild of every segment's graph in Qdrant, hours of CPU on this index, and a change to the segment size cap is a
rewrite of every segment ([The merge of the semantic segments](#the-merge-of-the-semantic-segments)). A decision of
this size gets a row in [DECISIONS.md](DECISIONS.md).

A changed layout constant is a rebuild of the semantic collection on **every box that runs that code**, started by
that box's next maintenance run after the code update: hours of disk work, with search unaffected. Unlike a change to
`deploy/FORMAT`, nothing holds such an update back. The waits above are the only brake: the embedding run finished, the
collection not `red`, the build lock free, the disk floor plus the rebuild's room, and Qdrant under 90% of its memory
cap.

## The monthly build

The month runs in this order: the build, then the semantic catch-up, then, once an operator has run the first one, the
reader's [pages pass](#article-pages).

`wiki-mirror-build.timer` fires on the **2nd of each month at 05:00 UTC** (plus up to an hour of random
delay). Wikimedia Enterprise publishes on the 1st at 00:00 UTC and recommends consuming between 04:00 and 08:00
UTC; the 2nd gives a day of margin. `Persistent=true` runs a missed build at the next boot. Check it with
`wiki-mirror status` (Schedule) or `systemctl list-timers wiki-mirror-build.timer`.

**Check `wiki-mirror status` after the 2nd, or let a monitor watch health ([Alerts](#alerts)).** Nothing pushes a
notification when a build fails: health turns `degraded` and a monitor that polls it tells you.

**The first unattended run, 2026-11-02, failed, and nobody saw it for 25 days.** It ran 17.7 hours and had indexed
31.1M of the 41.6M passages of that first (October) build when Qdrant was killed for memory: the container then had 16 GB, and Qdrant held the serving
keyword index, the semantic index and the new keyword index at once. The build unit had `Requires=` on Qdrant, so
each automatic Qdrant restart stopped the build and started it again at once, skipping `RestartSec`; six crashes in
nine minutes spent the day's six starts and systemd gave up. Killed by a signal, the build never wrote `failed`; after
a reboot systemd's `Result` read `success`, so `status` said `idle, last run ok` while health only turned `degraded`
when the snapshot passed 40 days. The half-built collection stayed loaded in Qdrant (about 4.7 GB). It was found on
2026-11-27 and resumed by hand to completion on the container, now at 32 GB. What changed because of it:

* The build and embed units have `Wants=` on Qdrant, not `Requires=`: a Qdrant crash fails the build once, and it
  resumes an hour later.
* The maintenance job marks a killed build `failed` ([What each run does](#what-each-run-does)), and `status` reads
  the build's own state as well as systemd's.
* A build deletes the keyword collections that are not serving before it creates its own (the debris of a failed
  run, and the previous rollback copy if it is still there), so Qdrant holds at most two keyword indexes
  ([D11](DECISIONS.md#d11)). It deletes nothing when the alias is missing or the collection it names cannot be
  served; the build log says so (`cleanup_skipped_...`). Between builds the maintenance job deletes the rollback
  copy 48 hours after the swap ([D23](DECISIONS.md#d23)).

Today the monthly job is a full build beside the live collection, then an alias swap (the rare-path design).
W3 (monthly in-place updates, [ROADMAP.md](ROADMAP.md)) will replace it with an update that reuses unchanged work
([DESIGN.md §12.6](DESIGN.md#126-the-monthly-update-w3)). On the 2nd the nightly update, if you enabled it, will
usually find the build running and defer.

## The nightly update

```bash
# wiki-mirror update
```

Root-run, fast-forward only, from `main`. It refuses while a build runs or if the checkout has local changes,
reinstalls the package under the pins in `constraints.txt`, syncs changed systemd units, restarts the **API** (not
Qdrant, not a build), waits for health, restarts a running image fetcher, and **rolls back** to the previous commit if the new one does not come
up within 60 seconds. [The reader](#the-reader) is part of the API process, so it needs no step of its own. A firewall change in the checkout is reported, not applied (the template is rendered for your
`site.env` first, so only a real difference is reported): apply it deliberately with
`/opt/wiki-mirror/deploy/install.sh`. If `site.env` cannot be rendered, the update says so and carries on.

**A box that only takes the update** gets the new code and unit files. It does not get the image fetcher's user,
directory or firewall rule until `install.sh` is re-run: the fetcher's unit is skipped and the reader keeps working,
loading images from Wikimedia once pages exist. No pages pass starts until an operator runs
[`wiki-mirror pages-now`](#article-pages).

**The image fetcher is restarted too.** After a healthy update, and after a rollback, the update runs
`systemctl try-restart wiki-mirror-media.service`, which touches only a running fetcher. If that restart fails the
update still succeeds: the log says `warning: could not restart wiki-mirror-media.service ...` and the update record's
detail ends with `; the image fetcher did not restart`. The one exception is the update that first brings this step:
it runs the old script, which restarts nothing, and no fetcher is running on such a box yet.

**The automatic nightly update is opt-in** ([D4](DECISIONS.md#d4) built it; the installer leaves it off). Enable it
with `install.sh --auto-update` or, any time, `systemctl enable --now wiki-mirror-update.timer`; turn it off with
`systemctl disable --now wiki-mirror-update.timer`. Re-running the installer never turns an enabled timer off.
**The trust model, plainly:** an enabled timer means your box runs whatever lands on the upstream `main` branch (or
on your fork's, if you cloned a fork), as root, every night, with a rollback only for code that fails to start.
Enable it only if you trust that branch and its maintainers that far. Without it, update by hand with
`wiki-mirror update` when you have read what changed.

Once enabled, `wiki-mirror-update.timer` runs `update.sh --unattended` at **02:20 local time**, plus up to five
minutes' random delay, `Persistent=true`. "Local" is the container's own time zone (see
[Run the installer](#5-run-the-installer)); check the next run with `systemctl list-timers wiki-mirror-update`. The
service runs as root (the checkout is root-owned), with no retry and no alert unit; nothing pushes a notification.
A `held`, `failed` or `rolled_back` run, and updates deferred for more than 4 days, turn `/v1/wiki/health`
`degraded`, which a monitor that polls it sees ([Alerts](#alerts)); they also show on `wiki-mirror status` and
`systemctl --failed`.

* **A box installed before the timer was opt-in** may already have it enabled; `systemctl list-timers
  wiki-mirror-update` shows. A new timer arriving with an update is installed but never enabled.
* **Every run is recorded** in `/var/lib/wiki-mirror/state/update.json` (`at`, `from`, `to`, `outcome`,
  `detail`, `unattended`, and `deferred_since`, when the current run of deferrals began). Health carries it as
  `update` and turns `degraded` on the bad outcomes (above), and `wiki-mirror status` prints a `last update` row.

Outcomes:

| Outcome | Meaning | Unit exit |
|---|---|---|
| `updated` | New code is serving. | 0 |
| `current` | Nothing new on `main`. | 0 |
| `deferred` | A build is running or holds `state/build.lock`. Nothing changed. By hand this is a refusal. | 0 |
| `held` | The target commit changes `deploy/FORMAT` and built data exists. Nothing changed; a person decides. By hand it refuses unless `--accept-format-change`. | 0 |
| `failed` | Stopped before or without a clean rollback: dirty or diverged checkout, no route to GitHub. | 1 |
| `rolled_back` | The new commit installed but the API did not become healthy; the previous commit is back. | 1 |

**Guards.**

* A build blocks the update and the update blocks a build: `update.sh` takes the build's lock
  (`state/build.lock`, non-blocking) for the whole run, so a build cannot start in the middle of a package swap.
  A build that tries exits "a build is already running", and its hourly retry starts it.
* The **format guard**: `deploy/FORMAT` holds `store=<schema> chunker=<fingerprint> index=<format>`,
  and a test keeps it equal to the code. Before merging, `update.sh` compares the running commit's FORMAT with
  the target's. If they differ (or the running commit has none) and built data exists (any `*.db` in
  `articles/`), the update is held. With no built data a format change goes ahead. A parser version change is
  not a format change: it only affects the next build.
* The update that first brings a guard is run by the old script, which lacks it; the next one is protected.

**Both services run `python -I`** (no `PYTHONPATH`, no user site, no working directory on `sys.path`). The API
unit has `RestartPreventExitStatus=2`: a configuration error stops it instead of looping.

**Because `main` can ship to boxes with the nightly update enabled, never push untested work to `main`.** See
[CONTRIBUTING.md](../CONTRIBUTING.md).

### Refreshing `constraints.txt`

The pins are exact, so nothing moves until you move it. Do this when `pyproject.toml`'s dependencies change, or to
take a newer set deliberately. On the workstation:

1. Rebuild the test environment (`python3 -m venv .venv`, `.venv/bin/pip install -e ".[dev]"`).
2. List the closure of the base dependencies with their installed versions, one
   `name==version` per line (not pytest, ruff or mypy). `pip install --dry-run --report - "."` against
   a clean venv gives the same set under the current pins; they must agree.
3. Run `.venv/bin/pytest -q` against exactly that set.
4. Check every pin has a wheel for the box (CPython 3.13, Debian 12's glibc 2.36, x86_64), one pin at a time so
   every failure is listed rather than the first:

   ```bash
   $ grep -E '^[A-Za-z0-9._-]+==' deploy/constraints.txt | while read -r pin; do
   >   .venv/bin/pip install --dry-run --no-deps --ignore-installed --only-binary=:all: \
   >     --implementation cp --python-version 3.13 --abi cp313 --abi abi3 --abi none \
   >     --platform manylinux2014_x86_64 --platform manylinux2010_x86_64 --platform manylinux1_x86_64 \
   >     $(for m in $(seq 5 36); do printf -- '--platform manylinux_2_%s_x86_64 ' "$m"; done) \
   >     --target "$(mktemp -d)" --quiet "$pin" >/dev/null 2>&1 || echo "NOWHEEL $pin"; done
   ```

   Every `--platform` is listed because pip does not expand `manylinux_2_36` to the older tags. It must print
   nothing. A `NOWHEEL` line means that version has no wheel for the box: pin the previous one, because the
   installer installs wheels only and fails loudly rather than compile on the box.
5. Commit the new file with the change that needed it. `tests/deploy/` checks it is exact, covers the direct
   dependencies, meets `pyproject.toml`'s floors, and is what both scripts install with.

`qdrant-client` is the one pin that does not take the newest release. Qdrant supports a client at most one minor
version from its server, so the client stays on the minor of `QDRANT_VERSION` in `deploy/install.sh` (`pyproject.toml`
caps it, and a test compares the two). Upgrade the server and the client together.

## Network

Input is SSH and :8300 from the site's LAN (`LAN_CIDR` in [`site.env`](#4-the-site-file)), nothing else. Output is
per user, because the destinations cannot be listed. Replies to connections already open are admitted before any of
this, and so is loopback (Qdrant, the API, a local Ollama) for every user but the image fetcher, which on loopback may
reach only DNS (port 53):

| User | May open | Why |
|---|---|---|
| `wikimirror` (the API) | When `site.env` names an embedding server: tcp to that one address and port, and nothing else. Without one: nothing. It is refused DNS and NTP too, so it cannot look a name up | The API embeds the question of a `semantic` or `hybrid` search itself ([D10](DECISIONS.md#d10), [Turning on semantic and hybrid search](#turning-on-semantic-and-hybrid-search)). A compromised API process can reach that one server with its key and no other host |
| `qdrant` | Nothing, with no exception | It is reached over loopback and dials nothing |
| `wikimirror-sync` (download, parse, index, embed, maintain) | tcp 443 to the internet, meaning anywhere except the private and shared ranges (10/8, 172.16/12, 192.168/16, 100.64/10); and, when `site.env` names an embedding server, tcp to that one address and port | The parse job handles editable web content, so it cannot reach a router or NAS admin page on the LAN (Enterprise and the S3 bucket its downloads redirect to cannot be named by address) |
| `wikimirror-media` (the reader's image fetcher) | tcp 443 to the Wikimedia addresses listed below, and nothing else beyond DNS, NTP and LAN ping. On loopback only DNS (port 53): not Qdrant, not the API port. Those refusals count in `service_refused` | Saves the images of articles people read ([Images](#images)) |
| `root` | tcp 80/443 anywhere (PyPI, GitHub), git-over-SSH to GitHub's published ranges (for an SSH clone), DHCP renewals (udp 68 to 67, LAN only) | Installs and updates; it parses nothing an attacker edits |
| `_apt` | tcp 80/443 over IPv4 | `apt` fetches as its own sandbox user |
| everyone else | DNS and NTP to the LAN resolver, ping to the LAN | Not given to `wikimirror` or `qdrant`: their refusals come first |

The API's rule and the build user's rule come from the same two lines in `site.env`, so a site without them has
neither. The `wikimirror` and `qdrant` refusals sit above every other accept except that one rule, on purpose, so
that no later rule can widen what those two may do.

**The fetcher's addresses** are seven elements: `185.15.58.0/23`, `91.198.174.0/24`, `195.200.68.0/24`,
`193.46.90.0/24`, `198.35.26.0/23`, `208.80.152.0/22` and `103.102.166.0/24`. Six are whole prefixes of Wikimedia's
published table (wikitech, `IP and AS allocations`, page edited 2026-12-17); the first is the upper half of the
seventh, `185.15.56.0/22`. Its lower half, `185.15.56.0/23`, holds Wikimedia Cloud Services, where anyone with an
account can run a server, so it is left out (wikitech, `Help:Cloud VPS IP space`, edited 2026-08-20). The list is a
tripwire: if Wikimedia moves, images stop being saved, the fetcher's failures and `out_refused` rise, and pages still
show their images from Wikimedia in the browser.

**Refused is rejected, not dropped.** Everything the output chain does not admit is refused with an immediate
error (a TCP reset or an ICMP admin-prohibited) after being counted (`out_refused`, `service_refused`) and,
rate-limited, logged with the prefix `wiki-mirror-egress-refused` (or `...-service-refused` for `wikimirror`,
`qdrant` and the image fetcher's loopback attempts; `journalctl -k | grep service-refused` names the destination). A silent drop would turn a blocked
connection into a hang for the whole connect timeout. Input stays a drop. **`service_refused` should stay at 0:** for
the API user it counts any connection except the one to the embedding server, for Qdrant any at all, and for the image
fetcher any connection over loopback except to port 53.

## Alerts

The mirror never sends an alert; a monitor you run asks it ([D12](DECISIONS.md#d12)). The monitor needs one key
and one rule: **poll `/v1/wiki/health` every 5 minutes, and alert when `status` is not `ok` or there is no
answer.** A box that is down cannot push anything, so the pull catches it too.

1. Make the monitor a key of its own, as root on the box. It is printed once; paste it into the monitor.

   ```bash
   # wiki-mirror key add monitor
   ```

2. Point the monitor at the health route with that key as a bearer token. For example, in Uptime Kuma, add an
   **HTTP(s) - Json Query** monitor:

   | Field | Value |
   |---|---|
   | URL | `http://192.0.2.10:8300/v1/wiki/health` (use the box's own address) |
   | Heartbeat interval | 300 seconds |
   | Json Query | `status` |
   | Expected Value | `ok` |
   | Headers | `{"Authorization": "Bearer <the monitor's key>"}` |

   A timeout, a refused connection, a 5xx and a 401 (the key was revoked) are all down to the monitor, which is
   what you want. When it alerts, `wiki-mirror status` on the box prints each reason on a red line, and
   `curl -s -H "Authorization: Bearer <key>" http://192.0.2.10:8300/v1/wiki/health` shows `reasons`.

3. Nothing changes on the box's firewall. The monitor connects in from the LAN like any other client, to the API port
   that `LAN_CIDR` already allows. The mirror opens no connection for it.

**What turns `status` to `degraded`** (each cause is a sentence in `reasons`, listed in
[API.md](API.md#get-v1wikihealth)):

- Qdrant did not answer, serving has a problem, or the alias moved and serving has not caught up;
- the last build `failed`, or the snapshot served is more than 40 days old (a monthly build that did not land);
- the maintenance job has not run for an hour, Qdrant was restarted after a failure in the last day, Qdrant holds
  more than 90% of its memory cap, a collection is held by the crash-loop guard, or the job cannot read Qdrant's
  unit;
- the last code update is `held` (a format change needs a person's decision), `failed` or `rolled_back`;
- code updates have been `deferred` for more than 4 days (a build or the embedding run holds the lock for about
  3 days at most);
- a running build has not stamped its state for 12 hours;
- the semantic index is complete but of an older snapshot than the one served, and the served one has been in place
  for more than 2 days (`SEMANTIC_BEHIND_DAYS`; [D15](DECISIONS.md#d15)): the catch-up that starts after each build
  did not run or did not finish. The reason names both snapshots and the days, and a box with no semantic index is
  never degraded by it;
- a served collection, keyword or semantic, holds another number of points than its state says, as the maintenance
  job counted it: the reason gives both numbers, and for the semantic one says to run `wiki-mirror embed-now --repair`
  ([A point count that differs from its state](#a-point-count-that-differs-from-its-state)). Qdrant 1.12.4 can give
  deleted points back on a restart; the cause clears within one maintenance run of the repair finishing.

`status` is `building` only for a first build, before anything is served: a monthly build on a serving box leaves
it `ok`. The `degraded` causes about the update and a stalled build do not override `building` or `empty`.

A `held` update keeps `status` at `degraded` every night until a person decides: accept it
(`wiki-mirror update --accept-format-change`, then `wiki-mirror build-now`), or a later run finds nothing to hold.
The semantic index is part of `status` only through the rule above, a catch-up that is days late, because nothing
depends on it unless a search asks for it ([D10](DECISIONS.md#d10)); an unpaired index (still indexing after a catch-up)
is not a fault. If you want to know when it pauses or fails, add a second check on `semantic.status` (`grey` or `red`).

## Failure modes and recovery

| Symptom | Cause | What to do |
|---|---|---|
| `wiki-mirror logs build` shows a login failure or 401 | Wrong Enterprise credentials, or the account was changed | Rewrite `enterprise.env` ([Install, step 3](#3-the-enterprise-account-and-sign-in)). The client logs in again on any 401 and refreshes its token for 90 days, so a persistent 401 is the credentials. |
| Build unit fails at once, "Assertion failed ... is not a mount point" | The NAS bind mount is missing (the host rebooted before NFS, or the share is down) | On the Proxmox host: `mount /mnt/wikipedia-mirror`, check `ls` shows the data, `pct reboot <ctid>`. The API is unaffected: it serves from local disk. |
| Installer or build says `wikimirror-sync` cannot write to the snapshots directory | NFS user mapping | Map all users on the share to the dataset's owner (on TrueNAS, **Mapall**; [Install, step 2](#2-storage-at-mntwikipedia)); restart the build. |
| The installer stops at "site file": missing, "still the shipped example", or a list of problems | `/etc/wiki-mirror/site.env` is absent, unedited, not owned by root or writable by others, holds a value that is not a valid network, address or port, or a `LAN_CIDR` that is not private, that your SSH session is outside of, or that this box has no address in | Edit or fix it ([Install, step 4](#4-the-site-file)) and run `install.sh` again. `install.sh --dry-run` lists every problem; `install.sh --show-firewall` prints what a valid file would produce. |
| The installer stops at "resolv.conf names a resolver outside the LAN" | A public resolver in `/etc/resolv.conf` (Proxmox or the DHCP lease put it there), or `LAN_CIDR` does not contain the real resolver | Pin the LAN resolver as the message says, or correct `LAN_CIDR`. |
| `wiki-mirror status` says `degraded` with an `error` row "<stage>: ... (see the build log)", and the build unit "last run FAILED" | A stage raised. The unit retries hourly, five times in a day, then stays failed | `wiki-mirror logs build` has the traceback. Fix the cause, then `wiki-mirror build-now` (clears the retry limit, resumes from the checkpoints). Exit 2 in the log is a configuration error and is not retried. |
| `wiki-mirror: build: a build is already running` (exit 1) | `state/build.lock` is held: a build, a hand-run stage, or the update | `wiki-mirror status` / `wiki-mirror logs build`. Nothing was changed. The lock goes with the process, so no stale lock survives a crash or reboot. |
| `systemctl status wiki-mirror-embed` says `failed`, or the unit is waiting to restart | The embedding run stopped: the embedding server was down or slow for over 15 minutes, refused the key (401, 403) or the model (404), or answered the wrong shape; or Qdrant failed. The unit retries 15 minutes later | `wiki-mirror logs embed` names the cause (never the key). A refusal does not fix itself: correct `embedding_url`, `embedding_model` or `/etc/wiki-mirror/embedding.env`, then `wiki-mirror embed-now`, which resumes from the checkpoint ([Interruptions and resuming](#interruptions-and-resuming)). Exit 2 is a configuration error (no `embedding_url`) and is not retried. |
| The embed unit shows `start-limit-hit` (`Result=start-limit-hit`) | Six starts failed within a day; the unit stays down rather than hammer a dead server | Fix the cause (previous row), then `wiki-mirror embed-now`: it clears the limit and resumes. Nothing is lost. |
| Embed stops "wikipedia_semantic_... exists but has no usable state" | The collection is there but `state/index_semantic_<born>.json` is missing, unreadable or another snapshot's. The run will not delete days of vectors on a guess | Restore the state file from a backup of `/var/lib/wiki-mirror/state/` if you have one. Otherwise start over: `curl -X DELETE http://127.0.0.1:6333/collections/wikipedia_semantic_<born>`, then `wiki-mirror embed-now`. |
| Embed stops "was started with different settings (chunker / model / dimensions / text form ...)" | The embedding settings or the code changed since the collection was started, so new vectors would not mix with the old | Put the setting back (`embedding_model`, `embedding_dimensions` in `mirror.yaml`) and `wiki-mirror embed-now`, or accept the cost of starting over: delete the collection and its state file, as in the previous row. |
| Embed logs "the checkpoint at page id N ... does not match Qdrant" | Qdrant holds fewer (or more) points than the state recorded, usually after a power loss or host crash | Nothing: the run steps its checkpoint back and re-embeds from there. See [Interruptions and resuming](#interruptions-and-resuming). Repeated every restart means Qdrant keeps losing data; check the disk and `wiki-mirror logs qdrant`. |
| `wiki-mirror search --mode semantic` (or `hybrid`) prints `error: semantic_unavailable: <reason>` | The service cannot serve that mode and says why: no usable semantic index for the snapshot served (normal after each monthly build, until the catch-up), or the embedding server could not embed the question | The reason is one of a fixed list: [When a search says `semantic_unavailable`](#when-a-search-says-semantic_unavailable). `lexical` is unaffected. |
| `service_refused` is above 0 in `wiki-mirror status`, after semantic search was turned on or the embedding server moved | The API user tried a connection the firewall refuses: usually `embedding_url` holds a hostname (the API cannot resolve one) or another port than `EMBEDDING_PORT`, or the ruleset was not re-applied after `site.env` changed. Anything else Qdrant or the API opens is a compromise until shown otherwise. The counter also counts the image fetcher's loopback attempts (port 53 aside), which the [Images](#images) check makes on purpose and nothing else should | On the Proxmox host `journalctl -k \| grep service-refused` names the destination. If it is the embedding server's address, write `embedding_url` with the address and port in `site.env` and `systemctl restart wiki-mirror`; if the rule is missing, run `install.sh` ([Turning on semantic and hybrid search](#turning-on-semantic-and-hybrid-search), step 3). If it is anywhere else, treat the API process as compromised. |
| Build fails "not enough free disk to create ..." | Less than `min_free_disk_gb` (20) free when it went to create a store or collection | `df -h /`; free space (see "no space" below) or lower the floor in `mirror.yaml` if you judge it too high; `wiki-mirror build-now`. |
| Parse fails "(N corrupt files deleted; download again)" | A snapshot chunk was truncated or corrupt (an interrupted download, an NFS fault) | Nothing to repair: the build deleted the bad file and its `.etag`. `wiki-mirror build-now` downloads those chunks again (they count against the monthly budget). Repeats on the same chunk point at the NAS. |
| Parse fails "holds a different snapshot" or "is already built ... from a different chunk list" | The store of that date is finished, and Enterprise now lists different chunks for it | The build will not mix two versions. Delete that date's store (`/var/lib/wiki-mirror/articles/<identifier>_<date>.db`) only if it is not the serving or the previous one, then `wiki-mirror build-now`. |
| Mirror `degraded`, `wiki-mirror logs api` says the snapshot "is N days old, past the 40-day limit" | The monthly build did not land | `wiki-mirror status` (Schedule, build unit), `systemctl list-timers`; `wiki-mirror build-now`. |
| Mirror `degraded`, `wiki-mirror logs api` says the collection "was indexed with chunker ... but this code cuts with ..." | The code that cuts passages changed since the served index was built | Rebuild the index. The next monthly snapshot is cut by the running code and replaces the old index; to fix it sooner, delete the served `wikipedia_lexical_<born>` collection by hand (search is down until `wiki-mirror build-now` finishes). |
| Build stops "no space left on device" | `/` full: two stores or two collections side by side (about 100 GB peak) | `df -h /`; `du -sh /var/lib/wiki-mirror/*`. A finished build deletes stores and index states older than the serving and rollback snapshots, and superseded collections, but keeps the store the semantic index is paired with (D13); if the disk is still full, delete by hand only article stores older than those two and the semantic index's (`ls /var/lib/wiki-mirror/articles`; the semantic one is `applied_snapshot` in `state/index_semantic_<born>.json`), never the serving one. Then `wiki-mirror build-now`. |
| Qdrant restarts repeatedly, `wiki-mirror logs qdrant` shows it killed; health says "Qdrant was restarted after a failure at ..." or "Qdrant holds N% of its memory cap" | Memory: the cap in the unit (`MemoryMax`) reached, or the container's 32 GB. Only anonymous (pinned) memory counts toward a kill, not page cache. On 2026-10-23 the cap was 20G and the semantic index was held in RAM (about 22.7 GB at rest), which could not fit ([D8](DECISIONS.md#d8)) | `wiki-mirror status` (Maintenance: Qdrant's memory against its cap and the last restart); `systemctl show wiki-mirror-qdrant -p NRestarts`. Check the semantic collection is on the layout the code names: the job reports a difference as a problem and puts it back (see [The maintenance job](#the-maintenance-job)); a graph or binary copy in RAM again is the first suspect. For the keyword collection, check it still has `max_optimization_threads: 1` and `max_segment_size: 400000` (`curl -s localhost:6333/collections/wikipedia_lexical`); lower `storage.performance.max_search_threads` in `qdrant.yaml`; do not run a build and heavy search together. Qdrant recovers from its WAL after a kill and the build resumes. A restart can leave a collection paused: next row. |
| Semantic index reads "paused - the maintenance job resumes it within 15 minutes" (collection status `grey`), usually after Qdrant restarted | Qdrant 1.12 does not restart pending optimizations after a restart until some update arrives, so the graph build stops where it was | Nothing, unless the job holds the collection (next row): it resumes it within 15 minutes and records the action. To do it now, `systemctl start wiki-mirror-maintain`. If it is still paused after a resume ("<name> is still paused after a resume at ..."), see [the problem sentences](#the-problem-sentences). If the job is not running, enable its timer ([Enabling it](#enabling-it)). |
| Health `degraded` with `<name> is held by the maintenance job: <held>`; `wiki-mirror status` shows `<name> is held: <reason>` | The crash-loop guard stopped the job resuming a paused collection ([The crash-loop guard](#the-crash-loop-guard)). Most often systemd has restarted Qdrant after a failure 2 or more times since it was last started by hand (`systemctl show wiki-mirror-qdrant -p NRestarts`), so the work may be what killed it. A box whose unit already shows 2 or more holds its paused collections until someone acts | Fix the cause first (`wiki-mirror logs qdrant`: the memory cap, the disk). Then resume by hand with the command at the end of the `held` text: `runuser -u wikimirror-sync -- curl -X PATCH http://127.0.0.1:6333/collections/<name> -H 'Content-Type: application/json' -d '{"optimizers_config":{}}'`, or start Qdrant by hand, which resets the count and gives the job its allowance again. A hold for memory, disk or an unreadable count lifts by itself once that clears. |
| Health `degraded` with `the semantic index holds <n> points but its state says <m>; run wiki-mirror embed-now --repair` | The semantic collection's exact count (taken by the maintenance job) differs from its state's. Usually a Qdrant 1.12.4 restart that gave deleted points back (2026-12-04), which a catch-up on top of would carry forward and then refuse. A deleted or old text is never served: a hit whose page the store lacks, or whose `text_hash` is not the stored article's, is dropped and logged by page id, and so is a resurrected point with an empty or partial payload (one warning per query counts them, `search.py` `_hit_of`; the search answers from the rest). Those points cost semantic results their passages until the repair; the keyword index is not affected | `wiki-mirror embed-now --repair --dry-run` (foreground, hours, writes nothing), then `wiki-mirror embed-now --repair` ([A point count that differs from its state](#a-point-count-that-differs-from-its-state)). |
| Health `degraded` with `the keyword index holds <n> points but its state says <m>; it was damaged since it was built` | The keyword collection's exact count differs from its build's. It has no repair | The next monthly build replaces it; to replace it sooner, delete the served `wikipedia_lexical_<born>` collection and `wiki-mirror build-now`, as in the chunker row above (keyword search is down until it ends). |
| Health `degraded` with `a repair of the semantic index was started and has written nothing for <n> hours` | A repair was refused (the trip, a Qdrant older than 1.12.5, a count that would not settle) or killed and left pending. While it is pending the state promises no count, so health cannot check the collection; two hours without a write means no run is carrying it on | `wiki-mirror logs embed` names why it stopped; fix that, then `wiki-mirror embed-now --repair` resumes it. |
| Health `degraded` with "the maintenance job could not read Qdrant's unit, so crashes and memory are not watched" | `systemctl` is missing, slow or failing, or its reply had no `LoadState` | `systemctl show wiki-mirror-qdrant -p LoadState`; `wiki-mirror logs maintain` names the reason. Clears on the next run that can read the unit. |
| Health `degraded` with "Qdrant's unit is not installed, so the maintenance job does not watch crashes and memory" | `wiki-mirror-qdrant.service` is missing | Run `/opt/wiki-mirror/deploy/install.sh`. |
| Health `degraded` with "the maintenance job last ran at ..., N minutes ago; its timer or the job has stopped", or `wiki-mirror status` warns that the timer is not enabled | The record is more than 60 minutes old: the timer is off, or every run is failing (exit 1: the record cannot be written) | `systemctl list-timers wiki-mirror-maintain`; `systemctl enable --now wiki-mirror-maintain.timer` if it is off; `wiki-mirror logs maintain` for a failing run (a full or unwritable `/var/lib/wiki-mirror/state`). The warning clears on the next successful run. |
| A client says the mirror is unavailable or gets 401 | Key mismatch or revoked, wrong URL, or the firewall | `curl -s -o /dev/null -w '%{http_code}\n' http://<mirror-host>:8300/v1/wiki/health` from the client should print 401 (reachable, key required); then check its key with `wiki-mirror key list`. |
| An agent gets 401 on `/mcp` | Key mistyped, revoked, or not added on this box | `wiki-mirror key list` shows who has a key. A lost key cannot be shown again: `wiki-mirror key revoke <name>`, then `wiki-mirror key add <name>`. |
| The reader's sign-in page says "The primary key cannot be used here" (403) | The primary key was pasted. It cannot be revoked and every agent's configuration holds it, so a browser is not allowed to keep it | `wiki-mirror key add reader` on the box and paste that key ([The reader](#the-reader)). |
| A browser that was signed in is sent back to the reader's sign-in page | Its key was revoked, or 30 days passed, or its cookies were cleared | `wiki-mirror key list`. If the name is gone and the person should still have access, `wiki-mirror key add reader` and sign in with the new key. |
| Sign-in, "Save preferences" or sign-out answers `403` `{"error": "forbidden", "detail": "cross-site request"}` | A reverse proxy in front of the service rewrites `Host`, so it no longer matches the browser's `Origin` | Have the proxy pass the original `Host` (nginx: `proxy_set_header Host $http_host;`). Without a proxy, it was a post from another site's page, which is refused on purpose. |
| `wiki-mirror status` says `degraded`; `wiki-mirror logs api` says "the article store for snapshot <date tag> (collection wikipedia_lexical_...) cannot be opened" | A build moved the alias (or the collection's `applied_snapshot` moved) but that snapshot's store is missing, unfinished or damaged | The old snapshot is still serving. `ls /var/lib/wiki-mirror/articles`; `wiki-mirror build-now` repeats parse and index (it resumes). The API picks the result up within 30 seconds. |
| `wiki-mirror status` says `degraded`, or the serving section has a `problem`; `wiki-mirror logs api` says "wikipedia_lexical_... has no usable index state" | `state/index_lexical_<born>.json` is missing, unreadable or unfinished: the collection has no record of which store it matches. The API will not guess "the newest store": a snippet cut from the wrong text would be cited with the wrong revision | Restore the file from a backup of `/var/lib/wiki-mirror/state/`; failing that delete the collection (`curl -X DELETE http://127.0.0.1:6333/collections/wikipedia_lexical_<born>` in the container; search is down until the rebuild ends) and run `wiki-mirror build-now`. |
| `wiki-mirror.service` fails at start, exit status 2, the log names `clients.json` | The clients file is not valid (a hand edit) | Fix or move it aside; it holds only key hashes. Restore agents with `wiki-mirror key add <name>` (a new key each). While running, a bad edit is ignored: the log says "keeping the last good client list". |
| `wiki-mirror update` fails "could not fetch from origin" on a box cloned over SSH (a private fork) | GitHub changed its SSH addresses and the `github_git` set in the firewall is stale | If the repository is public, switch to HTTPS for good: `git -C /opt/wiki-mirror remote set-url origin https://github.com/<owner>/<repo>.git`. For a private fork, root also has 443: `git -C /opt/wiki-mirror remote set-url origin ssh://git@ssh.github.com:443/<you>/<fork>.git` lets `wiki-mirror update` fetch, but the installer accepts SSH from `github.com` only, so set it back to `git@github.com:<you>/<fork>.git` once the set is refreshed from `api.github.com/meta`, before you re-run `install.sh`. A box cloned over HTTPS (the default) is not affected. |
| Health `update` says `deferred` ("update to <commit> waits: the build ...") | The nightly update found a build running or the lock held (a semantic build can run for days). Nothing changed; exit 0 | Nothing: it tries again the next night. To update now, wait for the build (`wiki-mirror logs build`) or stop it (`systemctl stop wiki-mirror-build`, it resumes later) and run `wiki-mirror update`. |
| Health `degraded` with "code updates have waited N days for a running build or job" | Updates have been deferred, night after night, for more than 4 days. The longest legitimate hold of the build lock is the full embedding run, about 3 days, so something holds it that should not | `systemctl status wiki-mirror-build wiki-mirror-embed` and `wiki-mirror logs embed` / `wiki-mirror logs build`: a run that is stuck rather than working. Stop it (`systemctl stop <unit>`; both resume from their checkpoints), then `wiki-mirror update`. |
| Health `degraded` with "the build has made no progress for N hours" | A build is in the downloading, parsing or indexing phase and has not stamped its state for 12 hours. A normal build stamps it every few seconds to minutes | `wiki-mirror status` and `wiki-mirror logs build`: a hung process (an NFS stall on the NAS, Qdrant not answering). `systemctl restart wiki-mirror-build` resumes from the checkpoints. |
| Health `degraded` with "the last code update is held: a format change needs a person's decision"; health `update` says `held` ("format store=... -> ...") | The target commit changes `FORMAT` and built data exists, so restarting the API on it would serve unreadable or misaligned data until a rebuild of many hours. Nothing changed; exit 0. It stays `degraded` until a person acts, so that nobody misses it | Decide: accept it (`wiki-mirror update --accept-format-change`, then `wiki-mirror build-now`). Leaving it keeps the old code serving but the status `degraded`; a later run that finds nothing to hold (say the commit was reverted on `main`) clears it. |
| Health `degraded` with "the last code update was rolled back", health `update` says `rolled_back`, the update unit is `failed` | The new commit installed but the API did not become healthy within 60 s, or its install or restart failed. The previous commit is back and serving | `journalctl -u wiki-mirror-update -n 80` and `journalctl -u wiki-mirror -n 50` name why. The same commit is tried again the next night (and fails again); fix it on `main`, or `systemctl disable --now wiki-mirror-update.timer` until you have. |
| Health `degraded` with "the last code update failed"; health `update` says `failed` ("stopped unexpectedly (exit N)", "the checkout has local changes", "could not fetch from origin", "cannot fast-forward") | The update stopped before or without a clean rollback: a dirty or diverged checkout, no route to GitHub, or an unexpected shell error. Only a message saying the rollback was incomplete means the box may be in neither version | The journal line starting `update:` names it. `git -C /opt/wiki-mirror status` for a local change (commit, stash or discard it: someone edited production). If the rollback was incomplete: compare `git -C /opt/wiki-mirror log --oneline -1` with `/opt/wiki-mirror/.venv/.installed-commit`, then `wiki-mirror update` or `git reset --hard <good commit>` and the pip lines in `update.sh`. |
| The reader says "this snapshot's article pages have not been built yet" | No pages file for the snapshot served: no first pass yet, a new snapshot whose pass has not finished, or a month whose catch-up used up its retries | `wiki-mirror status` (the pages line). If no pass is running, `wiki-mirror pages-now` ([Article pages](#article-pages)) |
| `wiki-mirror status` says the pages pass `last run FAILED` or `stopped part way`, or the settings page says `The last pass failed` or `No progress since` | A missing chunk on the NAS, a chunk that failed, no disk room, or the unit was stopped, killed or ran past 12 hours | `wiki-mirror logs pages`, which names the cause; fix it (a missing chunk means the NAS does not hold all of the snapshot's archives), then `wiki-mirror pages-now`: chunks already done are kept. Search and health are not affected |
| The reader says "this snapshot's article pages cannot be used and have to be built again" (a damaged file also logs `pages file unusable` in the API) | The `.pages` file is damaged, or was written by a cleaner version no longer served | `wiki-mirror pages-now` builds it again. If it says the file is already built and the reader still refuses it, delete that snapshot's `.pages` file under `/var/lib/wiki-mirror/articles` and run it again |
| The settings page says the image fetcher is `Off` | `media_contact` is unset, or the fetcher stopped | Set `media_contact` and `systemctl restart wiki-mirror-media` ([Images](#images)) |
| The settings page says the fetcher is `Not running` | No statistics exist: the unit has never started, or this box has not re-run `install.sh` (its directory is missing, so the unit is skipped) | `wiki-mirror status`, `wiki-mirror logs media`; run `install.sh`, then `systemctl restart wiki-mirror-media` |
| Images are not being saved: `Failures` or `out_refused` rising, or the fetcher is `Paused` | Wikimedia's addresses changed and the firewall prefixes are out of date, or Wikimedia is throttling (429, 503) | `wiki-mirror logs media`; `journalctl -k \| grep wiki-mirror` on the Proxmox host. A pause ends by itself; a prefix change needs the firewall template updated and `install.sh` re-run ([Network](#network)). Pages still show images from Wikimedia |
| The update record's detail (`wiki-mirror status`, `update detail`) ends with "the image fetcher did not restart"; the update log says `could not restart wiki-mirror-media.service` | The update went through, but `systemctl try-restart` of the fetcher failed, so it may still run the replaced code. Search is not affected | `systemctl restart wiki-mirror-media`; `wiki-mirror logs media` |
| `wiki-mirror: command not found` after `pct enter <ctid>` | Only a box installed before 2026-11-29: it lacks the `/usr/sbin/wiki-mirror` link, and `pct enter` has no `/usr/local/bin` on its PATH | Run `ln -sfn /opt/wiki-mirror/deploy/wiki-mirror /usr/sbin/wiki-mirror` once, or rerun `install.sh`; otherwise the update after the one that installed this change adds it (an update runs the previous version's script). |
| Locked out of SSH | A firewall mistake, often a `LAN_CIDR` that does not contain the machine you connect from | On the Proxmox host: `pct enter <ctid>`, then `nft flush ruleset`; fix `site.env` or the file and run `install.sh`. |
| Whole container lost | | Recreate the container and the bind mount, rewrite `/etc/wiki-mirror/site.env` (worth keeping a copy off the box), redo the Enterprise sign-in (and the deploy key, for a private fork), run `install.sh`, then give clients their keys (a *new* primary key is generated, and the client keys must be re-issued with `wiki-mirror key add`), then `wiki-mirror build-now`. Nothing on the box is irreplaceable: the snapshot is re-downloadable and everything else rebuilds from it. |

Where to look first, in order: `wiki-mirror status`, `wiki-mirror logs api`, `wiki-mirror logs build`, `wiki-mirror logs qdrant`,
`journalctl -u wiki-mirror-update`, `journalctl -k | grep wiki-mirror` on the Proxmox host.

## Uninstall

The installer puts everything in the places below and nothing else, so removing it is a short list. If the box is
dedicated, deleting the container or VM is simpler and removes the firewall too. As root on the box:

1. **Stop and disable the units** (the timers first, so nothing starts again):

   ```bash
   # systemctl disable --now wiki-mirror-update.timer wiki-mirror-build.timer wiki-mirror-maintain.timer
   # systemctl disable --now wiki-mirror.service wiki-mirror-media.service wiki-mirror-build.service wiki-mirror-update.service wiki-mirror-maintain.service wiki-mirror-embed.service wiki-mirror-pages.service wiki-mirror-qdrant.service
   ```

   (`wiki-mirror-build.service`, `wiki-mirror-update.service`, `wiki-mirror-maintain.service`,
   `wiki-mirror-embed.service` and `wiki-mirror-pages.service` are oneshots, and the embed and pages units are
   installed but never enabled; a "not loaded" or "no installation config" message for an idle one is fine.)
2. **Remove the unit files:**

   ```bash
   # rm /etc/systemd/system/wiki-mirror.service /etc/systemd/system/wiki-mirror-qdrant.service
   # rm /etc/systemd/system/wiki-mirror-build.service /etc/systemd/system/wiki-mirror-build.timer
   # rm /etc/systemd/system/wiki-mirror-embed.service /etc/systemd/system/wiki-mirror-pages.service
   # rm /etc/systemd/system/wiki-mirror-media.service
   # rm /etc/systemd/system/wiki-mirror-update.service /etc/systemd/system/wiki-mirror-update.timer
   # rm /etc/systemd/system/wiki-mirror-maintain.service /etc/systemd/system/wiki-mirror-maintain.timer
   # systemctl daemon-reload
   ```

3. **Remove the firewall.** Take the line `include "/etc/nftables.d/wiki-mirror.nft"` out of `/etc/nftables.conf`
   (edit the file; if the installer created `/etc/nftables.conf` it holds only that line and a `flush ruleset`), delete
   the ruleset file, and drop the live table, or the default-deny rules stay until the next reboot:

   ```bash
   # rm -f /etc/nftables.d/wiki-mirror.nft /etc/nftables.d/wiki-mirror.nft.previous
   # nft delete table inet wiki_mirror
   ```
4. **Remove the program, its data and its configuration:**

   ```bash
   # rm /usr/local/bin/wiki-mirror /usr/sbin/wiki-mirror
   # rm -rf /opt/wiki-mirror /var/lib/wiki-mirror /etc/wiki-mirror
   ```

   `/var/lib/wiki-mirror` holds the article store, the Qdrant index and the build state (rebuildable, but it is the
   14-hour build). `/etc/wiki-mirror` holds `enterprise.env` (your Enterprise password) and `mirror.env` (the primary
   key) and `clients.json` (key hashes); deleting it revokes every client key. Copy out anything you want to keep first.
5. **Remove the users and group:**

   ```bash
   # userdel wikimirror
   # userdel wikimirror-sync
   # userdel wikimirror-media
   # userdel qdrant          # also removes the group qdrant, which the installer made with it
   # groupdel wikimirror
   ```

   The installer created these four system users and the shared group `wikimirror`, with no home directories.
6. **The downloaded snapshots** are on your storage, not in the paths above: delete `/mnt/wikipedia/snapshots`
   (about 300 GB) if you want the space back. The mount itself (the NFS or bind-mount line in `/etc/fstab`, or the
   Proxmox `mp1` entry) is yours to remove; the installer never made it.
7. **If you cloned over SSH**, delete the deploy key (`/root/.ssh/wiki_mirror_deploy` and `.pub`) and remove it from
   the repository's Settings, Deploy keys on GitHub. The installer also added GitHub's host key to
   `/root/.ssh/known_hosts` if it was not there; leave it or remove that line.

**What the installer leaves behind**, on purpose: the Debian packages it installed (`git`, `curl`, `ca-certificates`,
`openssh-client`, `nftables`, `zstd`, `sqlite3`, `xz-utils`, and any build packages for Python; remove them with
`apt` if nothing else needs them), the CPython 3.13 it built from source under `/usr/local` (the interpreter in
`/usr/local/bin/python3.13` and its libraries), and the Qdrant binary `/usr/local/bin/qdrant`, which you can delete
(`rm /usr/local/bin/qdrant`). `nftables.service` stays enabled; with the include line gone it loads no wiki-mirror rules.

## Rules that are easy to get wrong

* **Live installs and `wiki-mirror build-now` are run by the operator**, not by a coding agent or CI.
* **Never put the Enterprise credentials in this repository**, in a log, or in a message. They live in
  `enterprise.env` on the box.
* **Never edit `clients.json` by hand**; use `wiki-mirror key`.
* **Never sign a browser in to the reader with the primary key.** The service refuses it; make a key with
  `wiki-mirror key add reader`.
* **Do not run a build and heavy searches together** on a long semantic build; they compete for Qdrant's memory.
* A `held` update is a decision for a person, and `--accept-format-change` commits to a rebuild.
