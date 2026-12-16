# VolView viewer - builder
#
# Builds a pinned VolView release and serves it under /volview/ behind nginx.
#
# The Orthanc VolView plugin ships an older build than the public site
# (volview.kitware.app), and that build fails to assemble the volume for some
# series. Serving the release ourselves avoids depending on the plugin's build.
#
# nginx (services/nginx/nginx.ssl.conf) proxies /volview/ to this container
# with the same authentication as before; the URL path is kept as is because
# the build uses --base=/volview/.

# Stage 1: build the application
FROM node:22-alpine AS builder

RUN apk add --no-cache curl tar

ARG VOLVIEW_VERSION=4.6.0
WORKDIR /usr/src
RUN curl -fsSL https://github.com/Kitware/VolView/archive/refs/tags/v${VOLVIEW_VERSION}.tar.gz \
        | tar -xz \
    && mv VolView-${VOLVIEW_VERSION} app

WORKDIR /usr/src/app
RUN npm ci --no-audit --no-fund \
    && npm run build -- --base=/volview/

# Stage 2: serve the static files under /volview/
FROM nginx:alpine

COPY --from=builder /usr/src/app/dist /usr/share/nginx/html/volview

EXPOSE 80
