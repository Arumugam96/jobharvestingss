FROM node:20-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
# Cache mount survives failed builds, so a retry on a flaky network resumes
# instead of re-downloading every package.
RUN --mount=type=cache,target=/root/.npm \
    npm ci --prefer-offline || npm ci --prefer-offline || npm ci --prefer-offline
COPY public ./public
COPY src ./src
# Same-origin deployment behind nginx — API calls use relative paths.
ENV REACT_APP_API_BASE_URL=""
RUN npm run build

FROM nginx:alpine
COPY --from=build /app/build /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 80
