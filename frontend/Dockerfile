# Build Stage
FROM node:18-slim AS build

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .
ARG VITE_API_BASE=https://api.tuempresainternacional.com
ENV VITE_API_BASE=${VITE_API_BASE}
ENV NODE_OPTIONS=--max-old-space-size=3072
RUN npm run build

# Production Stage (unprivileged nginx user UID 101 listening on 8080)
FROM nginxinc/nginx-unprivileged:alpine

COPY --chown=101:101 --from=build /app/dist /usr/share/nginx/html
COPY --chown=101:101 nginx.conf /etc/nginx/conf.d/default.conf

USER 101

EXPOSE 8080
CMD ["nginx", "-g", "daemon off;"]
