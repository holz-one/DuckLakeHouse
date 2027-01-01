# Orange Pi RV2 (RISC-V) Setup Guide with `uv`

This guide covers setting up an isolated Python environment on the Orange Pi RV2 running Ubuntu over SSH, configuring vendor-supplied `riscv64` ONNX Runtime wheels, resolving common RISC-V dependency pitfalls (such as NumPy 2.x ABI conflicts), and testing local INT4 LLM inference.

---
## 0. Install Ubuntu for Risc V

[Ubuntu developer images now available for OrangePi RV2: a low-cost RISC-V SBC](https://canonical.com/blog/ubuntu-developer-images-now-available-for-orangepi-rv2-a-low-cost-risc-v-sbc)

### My Tips

- I tried 3 SD Cards that failed before I could get the system to boot
- use a microSDXC SD card, mine had 3D NAND and UHS-I U3 ratings
- Don't Install SSD drives until after first boot
- After you have a working system, then install your SSD drives, only bottom is bootable
- Use the orangepi-settings to clone your system to the bottom NVME drive
- The system gets hot, get a case with a fan and heat sinks
- A good 5 Volt PSU with at least 4 amps, I'm using my Orange Pi 5 Plus PSU for this now
- GUI Apps for RISC-V are limited, Google doen't work in chromiumm
- Add a swap partition or file, good for building python modules like duckdb or pandas

#### Swap File
```bash
sudo fallocate -l 8G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
```

#### /etc/fstab
```bash
/swapfile none swap sw 0 0
```
*/swapfile* can be replaced with the UUID or LABEL of your swap partition, dev names have changed on be with this system, so ids listed in *sudo blkid* work best.

## 1. Environment Preparation & System Dependencies

Before creating a Python environment, install essential C/C++ development tools and Python headers needed for compiling native extensions on RISC-V.

```bash
sudo apt update
sudo apt install -y python3-dev build-essential cmake
```

## 2. Virtual Environment Setup using *uv*

Install UV:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh

```

Navigate to your workspace directory (e.g., */cluster*) and set up an isolated virtual environment using *uv*.
My second NVME drive is mounted on */cluster* 

```bash
cd /cluster

# Create the virtual environment
uv venv .venv

# Activate the virtual environment
source .venv/bin/activate

```


Note on File System Hardlinks: If you see a warning regarding hardlinks (*UV_LINK_MODE*), you can append export *UV_LINK_MODE=copy* to your *~/.bashrc* file.

Also if your using a terminal like Kitty, you might want to add *export TERM=xterm* so pasting in vim doesn't act up and mess with formating

## 3. Python modules for DuckLakeHouse

**Install Flask:**

```bash
uv pip install flask
```

**Install / Rebuild DuckDB (>= 2.0.0) & Extensions:**

- You need an active 8 GB swap file/partition to build DuckDB 2.0.0 from source on 4 GB RAM RISC-V (`riscv64`) boards.

```bash
uv pip install --upgrade "duckdb>=2.0.0"

# Verify DuckDB version and pre-install ducklake + postgres extensions:
python3 -c "import duckdb; print(duckdb.__version__); c=duckdb.connect(':memory:'); c.execute('INSTALL ducklake; INSTALL postgres; LOAD ducklake; LOAD postgres;')"
```

*duckdb-cli* is not avalable on RISC-V yet.

## 4. AI models

The RV2's AI models (ONNX Runtime GenAI, its RISC-V wheels, NumPy 1.x and converting models) are set up with
[HomeLabAIsrv](https://github.com/holz-one/HomeLabAIsrv): see its `docs/installation.md`. DuckLakeHouse passes AI
requests on to its hub ([AI models](11-ai-models.md)).

## 5. Increasing memory and making headless

OpenSSH isn't installed by default, so it will need to be installed to manage it remotly

```bash
sudo apt install openssh-server
sudo systemctl enable ssh
sudo systemctl start ssh
```

Stop Desktop enviroment

```bash
sudo systemctl disable gdm
sudo systemctl stop gdm

```

Stop Docker
```bash
sudo systemctl disable docker 
sudo systemctl stop docker
sudo systemctl disable docker.socket
sudo systemctl stop docker.socket
sudo systemctl disable containerd
sudo systemctl stop containerd

```
