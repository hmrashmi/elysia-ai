FROM node:22-slim

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY index.html tsconfig.json vite.config.ts ./
COPY public ./public
COPY assets ./assets
COPY src/App.tsx src/index.css src/main.tsx ./src/
COPY src/components ./src/components
COPY src/lib ./src/lib
COPY src/server ./src/server

RUN npm run build && npm prune --omit=dev

ENV NODE_ENV=production
ENV PORT=3000
ENV ELYSIA_DISABLE_AGENT=1

EXPOSE 3000

CMD ["npm", "run", "start"]
