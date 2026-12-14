# Ubuntu 22.04 on WSL2

## Windows PowerShell

Run `wsl -l -v` and confirm the chosen Ubuntu distro shows version 2. If this is a fresh machine with WSL support, use `wsl --install -d Ubuntu-22.04` in administrator PowerShell, follow Windows' restart instructions, and create your ordinary Ubuntu user. On an existing setup keep the existing distro and Docker context.

Run `notepad "$env:USERPROFILE\.wslconfig"`. Merge the three keys from `config/sample.wslconfig` into the existing `[wsl2]` section. For a new file use the following content.

```ini
[wsl2]
memory=5GB
processors=4
swap=4GB
```

Save work across all WSL distros before running `wsl --shutdown`. Reopen Ubuntu afterward. The limit applies to the WSL2 VM shared by its distributions. Allow free Windows disk space for swap, container layers, the browser cache and virtual disk growth. [Microsoft WSL settings](https://learn.microsoft.com/windows/wsl/wsl-config)

## Ubuntu terminal · extract and create the venv

Download releasepilot.zip to your Windows Downloads directory. The example uses the Windows profile hp. Use your actual profile name if different. Choose a new destination on the Linux filesystem to preserve permissions and avoid overwriting earlier edits.

```bash
sudo apt-get update && sudo apt-get install -y unzip curl ca-certificates python3-venv
mkdir -p ~/releasepilot-build
unzip -q /mnt/c/Users/hp/Downloads/releasepilot.zip -d ~/releasepilot-build
cd ~/releasepilot-build/releasepilot
bash scripts/setup.sh
source .venv/bin/activate
```

The script installs uv in .rp/bootstrap if needed, provisions Python 3.11, explicitly creates .venv, synchronizes uv.lock, installs local Node when needed, runs npm ci, installs Chromium's Ubuntu libraries and browser, then runs pytest. The browser dependency installation may request sudo. Ubuntu system Python remains available. The launcher detects the project-local Node. If setup was interrupted, rerun the same script. First install requires network access.

With uv already on PATH, the corresponding Python-only steps are:

```bash
uv python install 3.11
uv venv --allow-existing --python 3.11 .venv
source .venv/bin/activate
uv sync --locked
python -m pytest -q
releasepilot replay member bug
```

## Docker path A · existing native Ubuntu Engine

Inspect where the CLI points before starting anything. The application launchers explicitly select the native Unix socket and leave the global Docker context unchanged.

```bash
docker context ls
ls -l /var/run/docker.sock
ps -C dockerd -o pid,command
sudo docker --host unix:///var/run/docker.sock info --format '{{.Name}} {{.OperatingSystem}}'
docker compose version
```

Continue if this is the native daemon in the chosen Ubuntu distro. If it is stopped, use `sudo service docker start` or `sudo systemctl start docker` on a systemd-enabled distro. If the socket refers to Docker Desktop or there is an existing conflicting engine, use a separate dedicated Ubuntu WSL distro for the fresh path. Keep existing data and contexts intact.

## Docker path B · fresh native installation only

Use this path in a fresh Ubuntu distro without an existing engine, Desktop integration in that distro, or prior Docker data. Check with `dpkg -l | grep -E 'docker|containerd|runc'`, `ls -ld /var/lib/docker /var/lib/containerd` and `ls -l /var/run/docker.sock`. A missing path is normal on a new distro. Existing packages or data warrant using path A or selecting a separate fresh distro. Make no global Docker Desktop changes.

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" | sudo tee /etc/apt/sources.list.d/releasepilot-docker.list >/dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo service docker start
sudo docker --host unix:///var/run/docker.sock info --format '{{.ServerVersion}}'
docker compose version
```

The wrappers support an ordinary user outside the docker group. Group membership confers extensive privileges. A standard root-owned group-writable socket is assumed. If WSL's init cannot start the service, enable systemd in this distro as supported by your WSL version, restart WSL after saving work, and run `sudo systemctl start docker`. [Docker's Ubuntu installation guide](https://docs.docker.com/engine/install/ubuntu/) · [WSL systemd](https://learn.microsoft.com/windows/wsl/systemd)

## First live run

```bash
bash scripts/engine up
bash scripts/qa run standard
```

Start the DevOps broker in another terminal for incident demos. Both terminals must use the same checkout and state directory. For simple demos keep the default .rp directory. Stop the foreground broker with Ctrl+C. `bash scripts/engine down` removes the project's containers and network and retains the quotes volume.

## Measure on the 8 GB laptop

Collect measurements at idle, during one journey, and after browser teardown. Record sampling times, target release and mode. There are no host resource measurements from your laptop in this repository.

| Scope | Ubuntu command unless labeled | Interpretation |
|---|---|---|
| Containers | `sudo docker --host unix:///var/run/docker.sock stats --no-stream $(sudo docker --host unix:///var/run/docker.sock compose -p releasepilot ps -q)` | CPU and memory by target container |
| VM memory and swap | `free -h`, `swapon --show`, `vmstat 1 10` | VM total, available memory and paging activity |
| Browser and Python | `ps -eo pid,ppid,comm,rss,pcpu --sort=-rss | head -30` | Per-process RSS in KiB. Shared pages can be counted repeatedly. For proportional memory use /proc/PID/smaps_rollup when permitted. |
| Windows VM view | PowerShell `Get-Process -Name 'vmmem*' | Select-Object Name,WorkingSet64,CPU` | Windows view of the whole WSL VM |
| Disk | `df -h .; du -sh .venv node_modules .rp ~/.cache/ms-playwright; sudo docker system df` | Distinct consumers plus filesystem free space |
| Windows free space | PowerShell `Get-PSDrive C` | Capacity backing the expanding Linux virtual disk and swap |

For one measured run, `.venv/bin/python scripts/measure.py --interval 2 --windows -- bash scripts/qa run standard --mode agent` samples the VM, `docker stats`, the command's process tree (summed PSS, and RSS as an upper bound) and, with `--windows`, Windows `vmmem`, and writes them as separate labelled series with the sample interval and achieved gaps. Peaks are the maximum of the samples, so a spike between samples is missed, and `docker stats` itself takes about a second. The Compose limits of 192 MB and 64 MB bound the two application containers only. They say nothing about host-side Chromium, Python or the WSL VM.

VM usage already includes containers and host-side Linux processes. Keep these views in separate columns and never add them. Compare like-for-like runs on the same release. The browser, node_modules, images, venv, local evidence and SQLite databases stay outside the distribution ZIP.


## Back up and verify the quotes volume

Take a verified, private copy of the SQLite volume before replacing the backend image, changing the schema or moving to a new checkout. Run it from the checkout whose stack is running:

```bash
bash scripts/backup.sh --check-only          # validates identity, helper, destination and space; stops nothing
bash scripts/backup.sh                        # stops the stack, copies read-only, snapshots, verifies, migrates a copy
```

The destination defaults to `~/rp-backups` (created mode 0700; pass `--dest DIR` for another private directory you own). Before anything is stopped the script checks that the volume carries ReleasePilot's compose labels, that any running project containers belong to this checkout, that the helper image runs, that the destination is a real private directory with enough free space. The copy runs in a throwaway container with no network and the volume mounted read-only; the database and any write-ahead log are staged privately and SQLite recovers them on the copy, so a live WAL cannot silently lose committed rows. The result is one 0600 file plus a `.sha256` sidecar. If a step fails after the stop, the script prints the actual stack state and does not restart it. The volume is never deleted.
