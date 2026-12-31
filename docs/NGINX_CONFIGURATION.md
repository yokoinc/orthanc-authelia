# nginx

The only way into the stack. It asks Authelia who is signed in, tells Orthanc and
auth-service that person's group, and hands each request to the right service.

## What comes in

HTTPS, on `HTTPS_PORT` (`30443`). `HTTP_PORT` (`30080`) only sends browsers to
`https://`, port 443: never point a reverse proxy or a tunnel at it, they would
go round in circles.

- [Ports](CONFIGURATION.md#ports), and
  [behind a reverse proxy](CONFIGURATION.md#behind-a-reverse-proxy)
- [Certificate](SSL_SETUP.md)
- [Cloudflare tunnel](CLOUDFLARE_TUNNEL.md)

## Where it goes

| Address | Service |
|---|---|
| `/`, `/ui/`, `/studies/`, `/dicom-web/`, `/stone-webviewer/`… | Orthanc |
| `/ohif/` | OHIF |
| `/volview/` | VolView |
| `/share/`, `/auth/admin`, `/auth/tokens`, `/auth/setup`, `/api/admin/` | auth-service |
| The rest of `/auth/` and `/api/` | Authelia |

Authelia decides who may open each address (`access_control`, in its
`configuration.yml`), then Orthanc, which asks auth-service, decides about each
study.

## Files

All in `services/nginx/`:

| File | Content |
|---|---|
| `nginx.ssl.conf` | Every route, the rate limits, the log format. A route asks Authelia first, unless it says otherwise. The comments say why each one is the way it is |
| `conf.d/auth_request.conf` | Takes the user and the group Authelia returned, and says what to do when it refuses |
| `conf.d/auth_headers.conf` | The group told to Orthanc |
| The rest of `conf.d/` | Other headers: proxy, CORS, security |
| `docker-entrypoint.sh` | Prepares the certificate, then writes the configuration with the domain filled in |
| `error_pages/` | The 401, 403, 404, 500 and 502 pages |

`nginx.ssl.conf` and `conf.d/` are read from your machine: after a change, run
`sh scripts/apply.sh nginx`. The rest is in the image.
