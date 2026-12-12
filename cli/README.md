# mcscan — MC Server Scanner for the terminal

The terminal version of the MC Server Scanner Android app. It probes a range
of IPv4 addresses for Minecraft servers (Server List Ping, with a fallback to
the pre-1.7 ping) and prints each server it finds with its latency, version,
player count and colored MOTD. Results and the resume point are saved under
`~/.local/share/mcscan/`.

It needs only Python 3.8+, no extra packages.

> Only scan networks you own or have permission to scan.

## Install

**Arch Linux (AUR):**

```sh
yay -S mcscan-git            # or: paru -S mcscan-git
```

Without an AUR helper:

```sh
git clone https://aur.archlinux.org/mcscan-git.git
cd mcscan-git && makepkg -si
```

**From this repository (any distro):**

```sh
cd packaging/aur/mcscan-git && makepkg -si     # Arch
# or just run it:
python3 cli/mcscan.py --help
```

## Usage

```sh
mcscan scan 192.168.1.0/24              # a whole block
mcscan scan 203.0.113.0 -n 65536        # 65536 addresses from a start IP
mcscan scan 10.0.0.1:25566 -n 1000      # another port
mcscan resume -n 50000                  # carry on where the last scan stopped
mcscan ping play.example.org --raw      # full details for one server
mcscan list -v                          # saved servers, all details
mcscan list --json > servers.json
mcscan clear
```

Useful options: `-c` concurrency (default 256), `-t` connect timeout in
seconds (default 1), `--show-open` to also list open ports that don't answer
as Minecraft, `--json` for machine-readable output, `-q` to hide progress.
See `man mcscan`.

## Publishing to the AUR

`packaging/aur/mcscan-git/` holds the `PKGBUILD` and `.SRCINFO`. To publish
(needs an AUR account with your SSH key):

```sh
git clone ssh://aur@aur.archlinux.org/mcscan-git.git aur-mcscan-git
cp packaging/aur/mcscan-git/{PKGBUILD,.SRCINFO} aur-mcscan-git/
cd aur-mcscan-git
makepkg --printsrcinfo > .SRCINFO   # refresh after any PKGBUILD change
git add PKGBUILD .SRCINFO && git commit -m "Initial upload" && git push
```

The package builds from the repository's default branch, so merge the `cli/`
folder into `main` first.
