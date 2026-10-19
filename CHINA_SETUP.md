# China Network Setup Guide

This project is configured to use Chinese mirrors for faster package downloads.

## Configured Mirrors

### 1. Debian/Ubuntu APT (in Dockerfile)
- **Mirror**: Aliyun (`mirrors.aliyun.com`)
- **Applied to**: Docker image builds
- **Location**: `cloud/Dockerfile`

### 2. Python Packages (PyPI)
- **Mirror**: Aliyun PyPI (`https://mirrors.aliyun.com/pypi/simple/`)
- **Applied to**: 
  - Local development via `cloudctl.py`
  - Docker builds via `cloud/Dockerfile`
- **Environment variable**: `UV_INDEX`

## Automatic Configuration

These mirrors are configured automatically:
- ✅ `python cloudctl.py` commands use Aliyun PyPI mirror
- ✅ `docker compose build` uses Aliyun APT and PyPI mirrors
- ✅ No manual configuration needed

## Alternative Mirrors

If Aliyun mirror is slow or unavailable, you can switch to alternatives:

### Tsinghua University
```bash
export UV_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple/
```

### Tencent Cloud
```bash
export UV_INDEX=https://mirrors.cloud.tencent.com/pypi/simple/
```

### Douban
```bash
export UV_INDEX=https://pypi.doubanio.com/simple/
```

## Modifying Mirrors

### For Docker builds
Edit `cloud/Dockerfile`:
```dockerfile
# Change this line:
RUN sed -i 's/deb.debian.org/mirrors.aliyun.com/g' ...

# To use Tsinghua instead:
RUN sed -i 's/deb.debian.org/mirrors.tuna.tsinghua.edu.cn/g' ...
```

### For local development
Edit `cloudctl.py`:
```python
env.setdefault("UV_INDEX", "https://mirrors.aliyun.com/pypi/simple/")
```

Or set the environment variable before running:
```bash
export UV_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple/
python cloudctl.py up
```

## Network Requirements

The following still require direct internet access:
- ✅ Docker image pulls (`ghcr.io/astral-sh/uv`, `python:3.12-slim`)
- ✅ Alibaba Cloud API calls (OSS, OTS, ROS, Function Compute)
- ✅ DashScope API (transcription service)

If Docker image pulls are slow, consider:
1. Using a VPN during the initial `docker compose build`
2. Using a Docker registry mirror (requires Docker daemon config)
3. Pre-building images on a machine outside China and transferring them

## Troubleshooting

### apt-get still slow during Docker build
- Check if mirror substitution worked: rebuild and watch the apt sources
- Try a different mirror (Tsinghua, Tencent)
- Temporarily use VPN for the build

### uv still downloading from pypi.org
- Verify `UV_INDEX` is set: `echo $UV_INDEX`
- Check `cloudctl.py` has the mirror configuration
- Manually set before running: `export UV_INDEX=...`

### Build works but still slow
- First build always downloads more (cache building)
- Subsequent builds reuse cache and are much faster
- The Aliyun mirrors significantly reduce 502/timeout errors

## Expected Performance

With mirrors configured:
- **Without mirrors**: 5-15 minutes, frequent 502 errors
- **With Aliyun mirrors**: 2-5 minutes, rare errors
- **Subsequent builds**: <1 minute (cached)
