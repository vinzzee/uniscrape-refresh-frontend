# UniScrape Backend - Deployment Guide

This is the render backend for UniScrape. It uses Python, FastAPI, and Playwright
to open university pages in a real headless browser and return the fully rendered HTML
to the UniScrape frontend.

This solves the core problem: most university program listing pages load their content
with JavaScript after the page opens. A plain HTTP fetch never sees those programs.
Playwright opens a real Chromium browser, waits for everything to load, and returns
the complete page.

---

## What you need before starting

- A free Railway account (railway.app)
- A GitHub account with the UniScrape backend files in a repository
- About 15 minutes

---

## Part 1 - Put the backend files on GitHub

### Step 1 - Create a new GitHub repository

1. Go to github.com and sign in
2. Click the + icon in the top right, then New repository
3. Name it: `uniscrape-backend`
4. Set it to Private (this is your server code, keep it private)
5. Do NOT tick any of the initialise options
6. Click Create repository

### Step 2 - Upload the four backend files

1. On the empty repository page, click uploading an existing file
2. Upload all four files:
   - `main.py`
   - `requirements.txt`
   - `Dockerfile`
   - `README_BACKEND.md`
3. Click Commit changes

---

## Part 2 - Deploy on Railway

### Step 3 - Create a Railway account

1. Go to railway.app
2. Click Start a New Project
3. Sign up with your GitHub account - this is important, it lets Railway access your repos directly

### Step 4 - Create a new project

1. After signing in, click New Project
2. Click Deploy from GitHub repo
3. Find and select `uniscrape-backend` from the list
4. Click Deploy Now

Railway will start building immediately. It reads the Dockerfile automatically.
The first build takes 3 to 5 minutes because it downloads the Playwright image
which is large. Subsequent deploys are much faster.

### Step 5 - Watch the build logs

1. Click on your new project to open it
2. Click on the service that appears (it will have a random name)
3. Click the Deployments tab
4. Click on the active deployment to see logs
5. Wait until you see the line: `Playwright browser started.`
6. If you see any red error lines, copy them and share - something needs fixing

### Step 6 - Get your Railway URL

1. Once deployed, click the Settings tab on your service
2. Scroll down to Networking
3. Click Generate Domain
4. Railway gives you a URL like: `uniscrape-backend-production.up.railway.app`
5. Copy this URL - you need it to test and to connect the frontend

### Step 7 - Test the backend is working

Open your browser and go to:

```
https://YOUR-RAILWAY-URL.up.railway.app/
```

You should see:

```json
{"status": "ok", "service": "uniscrape-render-api"}
```

If you see that, the backend is running correctly.

Now test the protected API. Sign in through the UniScrape frontend and copy the
approved session token it returns, then open:
(replacing the Railway URL with yours):

```
https://YOUR-RAILWAY-URL.up.railway.app/docs
```

This opens the automatic API documentation page. You can test the /render endpoint
directly from this page:

1. Click **Authorize** and enter the session token.
2. Click POST /render
3. Click Try it out
4. Paste this into the request body:
   ```json
   {"url": "https://www.hw.ac.uk/study/postgraduate.htm"}
   ```
5. Click Execute
6. Scroll down to see the response
7. The html field should contain a long string of rendered HTML
8. If it is long and contains program names, the backend is working perfectly

`/render`, `/extract`, and `/crawl` require
`Authorization: Bearer <session_token>`. Extraction payloads do not require a
`password`. The `/verify-access` endpoint remains only as a deprecated
compatibility endpoint for old clients and is not used by current extraction.

`POST /extract` is the primary full extraction route for the frontend.
`POST /crawl` is the direct crawl/detail route used internally by Depth-1 and
for crawl diagnostics. Both routes pass their final rows through the same
response-contract finalizer and return `catalogRows` in catalog mode plus both
`programmes` and `programs` in audit mode.

Swagger remains enabled by default. Set
`DISABLE_DOCS_IN_PRODUCTION=true` to disable `/docs`, `/redoc`, and
`/openapi.json` in a production deployment.

---

## Part 3 - Connect the custom domain (optional but recommended)

This sets up `api.uniscrape.com` to point to your Railway backend.

### Step 8 - Add the custom domain in Railway

1. In your Railway service, click Settings
2. Scroll to Networking
3. Under Custom Domain, click Add Custom Domain
4. Type: `api.uniscrape.com`
5. Railway will show you a CNAME record to add

### Step 9 - Add the DNS record in Cloudflare

1. Go to dash.cloudflare.com
2. Click on uniscrape.com
3. Click DNS in the left sidebar
4. Click Add record
5. Type: CNAME
6. Name: api
7. Target: paste the CNAME value Railway showed you (looks like something.railway.app)
8. Proxy status: turn the orange cloud OFF (set to DNS only, grey cloud)
   - This is important - Railway needs direct DNS, not Cloudflare proxying
9. Click Save

### Step 10 - Verify the custom domain

1. Wait about 2 minutes for DNS to propagate
2. Go to https://api.uniscrape.com/
3. You should see the same health check response as before

---

## Part 4 - Connect the frontend

Once the backend URL is confirmed working, one line needs to change in the
UniScrape frontend `app.js`.

Find this constant near the top of app.js:

```javascript
const WORKER_URL = "https://uniscrape-proxy.itsvineth05.workers.dev";
```

A new constant needs to be added alongside it:

```javascript
const RENDER_API_URL = "https://api.uniscrape.com/render";
```

The frontend will then call this endpoint when the static Cloudflare Worker
fetch returns weak or empty markdown. The full frontend wiring is a separate
update - instructions will be provided when the backend is confirmed working.

---

## Part 5 - Ongoing maintenance

### Updating the backend

Whenever you push new commits to the `uniscrape-backend` GitHub repo,
Railway automatically redeploys. No manual steps needed.

### Monitoring

In Railway, click on your service and then the Metrics tab to see
CPU and memory usage. The backend should be lightweight - each render
takes 2 to 5 seconds and uses moderate memory.

### Costs

Railway's free tier (Hobby plan) gives $5 of credit per month.
Each render request uses approximately $0.0002 of Railway credit.
At that rate $5 covers roughly 25,000 render requests per month
which is far more than enough for this team's usage.

If you exceed the free credit, Railway charges $0.000463 per GB-second
of compute. A typical month of normal UniScrape usage should cost
under $2 total.

---

## Troubleshooting

### Build fails with "no space left on device"
The Playwright image is large (~1.5GB). Railway's free tier has enough space
but if this appears, go to Railway project settings and click Clear Build Cache,
then redeploy.

### Health check passes but /render returns 503
The browser is still starting up. Wait 10 seconds and try again.
If it persists, check the deployment logs for Playwright errors.

### /render times out on some university pages
Some universities block headless browsers. The backend will return a 504 error.
For these sites, the frontend falls back to the static Cloudflare Worker fetch.
This is expected behaviour.

### CORS errors in the browser console
The ALLOWED_ORIGINS in main.py must match your exact frontend domain.
If you see CORS errors, check that `https://www.uniscrape.com` is in the list.

---

*UniScrape Backend v1.0 - May 2026*
