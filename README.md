# CPA ChatGPT Web Image Plugin

[English](README.md) | [简体中文](README_CN.md)

A [CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI) plugin that intercepts `gpt-image-2` Images API requests and generates images through the ChatGPT web `picture_v2` flow with Codex OAuth credentials already managed by CPA.

Repository: https://github.com/wmn1525/cpa-plugin-chatgptimage2

## Features

- Intercepts only `POST /v1/images/generations` and `POST /v1/images/edits` requests using `gpt-image-2`.
- Reuses enabled Codex OAuth credentials from CPA through `host.auth.list/get`.
- Does not copy credential files, persist access tokens, or log sensitive tokens.
- Implements the ChatGPT web image flow with `curl_cffi`, browser fingerprints, Sentinel/PoW, uploads, SSE parsing, polling, image downloads, and conversation cleanup.
- Supports JSON and multipart image edits, data URLs, remote images, multiple input images, and masks.
- Supports `n=1-4`, ordered parallel generation, credential rotation, and in-memory cooldowns.
- Supports non-streaming responses and CPA-compatible SSE output.
- Does not deploy or require a separate chatgpt2api service.
- Does not call CPA's native Codex image-generation endpoint.

## Components

- `cpaimage.dll` / `cpaimage.so`: self-contained CPA library that verifies and extracts its embedded helper to the user cache on first use.
- `cpaimage-helper.exe` / `cpaimage-helper`: used only for source builds and advanced overrides; store installations do not need this file.

## Supported Platforms

| Platform | Architecture | Store file |
|---|---|---|
| Windows | amd64 | `cpaimage.dll` |
| Linux | amd64 | `cpaimage.so` |
| Linux | arm64 | `cpaimage.so` |

CPA v7.2.86 or later is required. Linux release binaries target Debian Bookworm-compatible glibc environments, including the official CPA Docker image.

## Configuration

```yaml
plugins:
  enabled: true
  dir: "/CLIProxyAPI/plugins"
  configs:
    cpaimage:
      enabled: true
      priority: 100
      model: "gpt-image-2"
      base_url: "https://chatgpt.com"
      request_timeout: "20m"
      proxy_url: ""
      cf_cookies: ""
      cleanup_conversation: true
      follow_cpa_routing: true
      routing_strategy: "auto"
```

Normal installations do not set `helper_path`. Set an absolute path only when debugging an external helper, for example:

```yaml
helper_path: "C:/CLIProxyAPI/plugins/windows/amd64/cpaimage-helper.exe"
```

### Fields

| Field | Type | Default | Description |
|---|---|---|---|
| `enabled` | boolean | `true` | Enables or disables this plugin. |
| `priority` | integer | `100` | CPA plugin routing priority. |
| `model` | string | `gpt-image-2` | Model name(s) routed to this plugin (comma-separated aliases, e.g. `gpt-image-2-web`). |
| `base_url` | string | `https://chatgpt.com` | ChatGPT web upstream or local mock service. |
| `request_timeout` | duration | `20m` | Total timeout for one image request. |
| `proxy_url` | string | empty | HTTP, HTTPS, or SOCKS5 proxy. |
| `cf_cookies` | string | empty | Optional Cloudflare cookie string. |
| `cleanup_conversation` | boolean | `true` | Removes the generated web conversation after each request (success, error, or timeout). |
| `follow_cpa_routing` | boolean | `true` | Follows CPA routing priority tiers, weights, and same-tier strategy; set `false` for flat round-robin across all accounts. |
| `routing_strategy` | enum | `auto` | Same-tier strategy: `auto` (reads CPA `routing.strategy`), `round-robin`, `weighted-round-robin`, or `fill-first`. |
| `helper_path` | string | embedded helper | Advanced override: absolute or working-directory-relative external helper path. |

A credential-level `proxy_url` takes precedence over the global plugin proxy.

## CPA Plugin Store

Once the entry is available in the official store, search for `cpaimage` in CPA Management and click Install. The installer writes `cpaimage-v0.1.8.dll` or `cpaimage-v0.1.8.so`; fully restart CPA after installation. Use the GitHub Release instructions below while the store entry is pending.

## Linux Docker Installation from GitHub Releases

Release page: https://github.com/wmn1525/cpa-plugin-chatgptimage2/releases

Release assets are named as follows:

```text
cpaimage_0.1.8_windows_amd64.zip
cpaimage_0.1.8_linux_amd64.zip
cpaimage_0.1.8_linux_arm64.zip
checksums.txt
```

Each ZIP contains only the platform library at its root; the helper is embedded. Linux `tar.gz` files may remain available for manual installation.

### 1. Mount a Persistent Plugin Directory

Add the plugin volume to the existing CPA Compose service while keeping its current ports and volumes:

```yaml
services:
  cli-proxy-api:
    volumes:
      - ./config.yaml:/CLIProxyAPI/config.yaml
      - ./auths:/root/.cli-proxy-api
      - ./logs:/CLIProxyAPI/logs
      - ./plugins:/CLIProxyAPI/plugins
```

### 2. Download and Extract the Plugin

```bash
REPO="wmn1525/cpa-plugin-chatgptimage2"
VERSION="0.1.8"

case "$(uname -m)" in
  x86_64) ARCH="amd64" ;;
  aarch64|arm64) ARCH="arm64" ;;
  *) echo "Unsupported architecture"; exit 1 ;;
esac

ASSET="cpaimage_${VERSION}_linux_${ARCH}.tar.gz"
mkdir -p "./plugins/linux/${ARCH}"

curl -fL \
  "https://github.com/${REPO}/releases/download/v${VERSION}/${ASSET}" \
  -o "/tmp/${ASSET}"
curl -fL \
  "https://github.com/${REPO}/releases/download/v${VERSION}/checksums.txt" \
  -o /tmp/checksums.txt

cd /tmp
grep " ${ASSET}$" checksums.txt | sha256sum -c -
cd -

rm -f "./plugins/linux/${ARCH}"/cpaimage-v*.so \
      "./plugins/linux/${ARCH}/cpaimage-helper"
tar -xzf "/tmp/${ASSET}" -C "./plugins/linux/${ARCH}"
chmod 0755 "./plugins/linux/${ARCH}/cpaimage.so"
```

### 3. Restart CPA

Merge the configuration shown above into `config.yaml`, then recreate the CPA container:

```bash
docker compose up -d --force-recreate cli-proxy-api
docker compose logs cli-proxy-api 2>&1 | grep -E "cpaimage|plugin registered|pluginhost"
```

A successful load includes:

```text
pluginhost: plugin registered plugin_id=cpaimage
```

Do not use `docker cp` as the permanent installation method unless the container path is backed by a volume. Files copied only into a container disappear when it is recreated.

## Windows Installation

Download and extract `cpaimage_0.1.8_windows_amd64.zip`. The ZIP contains only `cpaimage.dll`; run the following from the extracted directory:

```powershell
$target = "C:\CLIProxyAPI\plugins\windows\amd64"
New-Item -ItemType Directory -Force $target | Out-Null
Get-ChildItem $target -Filter "cpaimage-v*.dll" -File | Remove-Item -Force
Remove-Item "$target\cpaimage-helper.exe" -Force -ErrorAction SilentlyContinue
Copy-Item ".\cpaimage.dll" $target -Force
```

The files are installed to:

```text
C:\CLIProxyAPI\plugins\windows\amd64\cpaimage.dll
```

The repository's `scripts/install.ps1` performs the same operation. Stale versioned files must be removed before a full CPA restart. No `helper_path` is required.

## Credential Management

Upload Codex OAuth JSON through the existing CPA management page or Management API. No separate credential pool is required.

The credential must contain at least:

```json
{
  "type": "codex",
  "access_token": "..."
}
```

The plugin discovers newly uploaded or refreshed credentials on subsequent requests. Authentication failures, rate limits, and temporary network errors trigger credential rotation and an in-memory cooldown.

For JWT credentials, the plugin checks `exp` and only selects a token whose remaining lifetime covers `request_timeout` plus a 30-second margin. Opaque tokens without a parseable `exp` are still validated by the upstream. If a credential returns 401 during generation, polling, or download, the helper releases it immediately and switches accounts. If every credential in the request snapshot has expired, the DLL calls CPA `auth.list/get` once more so the same request can retry with a token CPA has just refreshed. Old and refreshed tokens use distinct in-memory cooldown keys.

Credential uploads do not restart the helper. Repeated CPA configuration reloads keep the current helper, while a real helper-path change routes new requests to a new process and lets the old process finish all in-flight generations before shutdown. Busy credentials are skipped without blocking other available accounts.

## API Examples

### Image Generation

```bash
curl http://127.0.0.1:8317/v1/images/generations \
  -H "Authorization: Bearer YOUR_CPA_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-image-2",
    "prompt": "A cat floating in space",
    "n": 1,
    "response_format": "b64_json"
  }'
```

### Image Edit

```bash
curl http://127.0.0.1:8317/v1/images/edits \
  -H "Authorization: Bearer YOUR_CPA_API_KEY" \
  -F "model=gpt-image-2" \
  -F "prompt=Change the scene to a cyberpunk night" \
  -F "image=@input.png"
```

### Streaming Request

```json
{
  "model": "gpt-image-2",
  "prompt": "Tokyo streets on a rainy night",
  "stream": true
}
```

The web flow normally emits one final `image.generation.result` SSE event after the image is complete. Partial-image progress is not guaranteed.

## Local Builds

### Linux Release Packages with Docker Buildx

Docker Desktop or Docker Engine with Buildx is required:

```powershell
.\scripts\build-linux-release.ps1 -Version "0.1.8" -Arch "all"
```

Build one architecture only:

```powershell
.\scripts\build-linux-release.ps1 -Version "0.1.8" -Arch "amd64"
```

Packages and `checksums.txt` are written to `dist/`.

### Windows Build

Requirements:

- Go 1.26
- MinGW-w64 GCC
- Python 3.12
- Dependencies from `requirements-helper.txt`

```powershell
py -3.12 -m pip install -r requirements-helper.txt
.\scripts\build.ps1 -Version "0.1.8"
```

## GitHub Releases

The workflow at `.github/workflows/release.yml` builds Windows amd64 plus Linux amd64 and arm64 archives. Push a release branch to start the build; the workflow creates the Git tag and GitHub Release after every asset has been verified:

```bash
git push origin HEAD:release/v0.1.8
```

Do not push the `v0.1.8` tag or create the Release manually. The workflow creates a draft, uploads and verifies every asset, and publishes it together with the tag only after all platform builds succeed.

Manual workflow runs create downloadable Actions artifacts but do not create a formal Release. The temporary `release/v0.1.8` branch may be deleted after publication.

## Tests

```powershell
go test -race .
go vet .
py -3.12 -m unittest -v tests.test_helper tests.test_helper_exe
```

The integration test starts a real CPA v7.2.86 process with a local mock ChatGPT service:

```powershell
.\scripts\integration-test.ps1
```

The integration test always runs exactly 100 image requests and verifies 100/100 success, configuration hot reloads, credential hot uploads, and account rotation after a credential returns 401 while in use. To load-test an already running CPA instance:

```powershell
.\scripts\load-test.ps1 `
  -BaseUrl "http://127.0.0.1:8317/v1" `
  -ApiKey "YOUR_CPA_API_KEY" `
  -Total 100 -Concurrency 20
```

## Acknowledgements

The ChatGPT web request sequence, Sentinel/PoW implementation, upload flow, and result parsing were developed with reference to [basketikun/chatgpt2api](https://github.com/basketikun/chatgpt2api). Thanks to its contributors for the original research and implementation.

## Limitations

- Only `gpt-image-2` Images API requests are intercepted.
- Chat Completions, Responses, `gpt-image-1.5`, xAI, and custom image models are not intercepted.
- Forced Arkose challenges return an explicit error; automatic Arkose solving is not included.
- If all CPA credentials fail, the plugin returns an OpenAI-compatible error and does not fall back to native CPA image generation.

## Uninstall

Remove `cpaimage.dll`/`cpaimage.so`, `cpaimage-v*.dll`/`cpaimage-v*.so`, and any old helper from the platform plugin directory, remove `plugins.configs.cpaimage` from CPA configuration, and restart CPA.

This project uses the [MIT License](LICENSE). Additional third-party sources and notices are documented in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
