# 🛣️ RoadHealth AI — Complete Setup & Run Guide

This guide explains step-by-step how to configure and run **RoadHealth AI** on a new computer after receiving it as a ZIP file (where `.env` is empty or missing, dependencies are uninstalled, and the database is uninitialized).

---

## 📑 Table of Contents
1. [System Requirements & Prerequisites](#1-system-requirements--prerequisites)
2. [Step 1: Extract the ZIP Archive](#2-step-1-extract-the-zip-archive)
3. [Step 2: Configure the Environment (`.env`)](#3-step-2-configure-the-environment-env)
4. [Step 3: Add Your Google Gemini API Key](#4-step-3-add-your-google-gemini-api-key)
5. [Step 4: Set Up the Database & Default Accounts](#5-step-4-set-up-the-database--default-accounts)
6. [Step 5: Set Up the Python AI Gateway](#6-step-5-set-up-the-python-ai-gateway)
7. [Step 6: Install Frontend Dependencies](#7-step-6-install-frontend-dependencies)
8. [Step 7: How to Start the Project](#8-step-7-how-to-start-the-project)
9. [Step 8: How to Stop the Project](#9-step-8-how-to-stop-the-project)
10. [Troubleshooting & Common Questions](#10-troubleshooting--common-questions)

---

## 1. System Requirements & Prerequisites

Make sure the following software is installed on your computer:

| Software | Minimum Version | Download Link | Verification Command |
| :--- | :--- | :--- | :--- |
| **PHP** | 8.2 or higher | [php.net](https://www.php.net/downloads) or via XAMPP | `php -v` |
| **Composer** | 2.x | [getcomposer.org](https://getcomposer.org/download/) | `composer -v` |
| **Node.js & NPM** | 18.x or higher | [nodejs.org](https://nodejs.org/) | `node -v` & `npm -v` |
| **Python** | 3.9 or higher | [python.org](https://www.python.org/downloads/) | `python --version` |

> [!NOTE]
> **Windows Users**: Ensure that PHP, Composer, Python, and Node.js are added to your system `PATH` environment variable so they can be run from any terminal.

---

## 2. Step 1: Extract the ZIP Archive

1. Unzip the downloaded file (`ROADHEALTH_AI.zip`) into a directory of your choice (for example: `C:\Projects\ROADHEALTH_AI` or `~/ROADHEALTH_AI`).
2. Open a terminal (PowerShell, Command Prompt, or Bash) inside the project folder:
   ```bash
   cd ROADHEALTH_AI
   ```

---

## 3. Step 2: Configure the Environment (`.env`)

When transferring projects via ZIP or Git, `.env` files are intentionally kept empty or excluded to prevent leaking secrets. An example template named `.env.example` is provided in the root folder.

### 2.1 Copy the Example Environment File

- **On Windows (Command Prompt):**
  ```cmd
  copy .env.example .env
  ```
- **On Windows (PowerShell):**
  ```powershell
  Copy-Item .env.example -Destination .env
  ```
- **On Linux / macOS:**
  ```bash
  cp .env.example .env
  ```

### 2.2 Install PHP Dependencies
Install the required Laravel packages:
```bash
composer install
```

### 2.3 Generate Laravel Application Key
Run the following command to generate a unique encryption key for your application in `.env`:
```bash
php artisan key:generate
```

---

## 4. Step 3: Add Your Google Gemini API Key

RoadHealth AI uses **Google Gemini** multimodal models (`gemini-2.5-flash` / `gemini-2.0-flash`) for AI-based pavement defect detection, classification, and civil engineer chatbot queries.

### 4.1 How to Obtain a Free Gemini API Key
1. Go to **[Google AI Studio](https://aistudio.google.com/)**.
2. Sign in with your Google account.
3. Click the **"Get API key"** button on the left sidebar.
4. Click **"Create API key"** (you can create one in a new or existing Google Cloud project at no cost).
5. Copy your generated key (it looks like: `AIzaSy...`).

### 4.2 Where to Paste Your API Key
You can add your key in **either** location below (the system checks both):

#### Option A: In the Root `.env` file (Recommended)
Open `.env` in any text editor (VS Code, Notepad, etc.) and paste your key at the bottom:
```env
# Google Gemini AI Key
GEMINI_API_KEY="AIzaSyYourGeneratedGeminiKeyHere"
```

#### Option B: In the `python-api/.env` file
You can also create or edit `python-api/.env`:
```env
GEMINI_API_KEY="AIzaSyYourGeneratedGeminiKeyHere"
```

---

## 5. Step 4: Set Up the Database & Default Accounts

You can use either **SQLite** (instant, zero-configuration) or **MySQL**.

### Choice A: SQLite (Recommended & Easiest)
SQLite requires **no external database server**. Everything is stored inside a single local file.

1. In your root `.env`, ensure the database connection is set to `sqlite`:
   ```env
   DB_CONNECTION=sqlite
   # Leave the other DB_ lines commented out with #
   ```
2. Create the SQLite database file if it does not already exist:
   - **Windows (PowerShell):**
     ```powershell
     New-Item -ItemType File -Path database/database.sqlite -Force
     ```
   - **Windows (Command Prompt):**
     ```cmd
     type nul > database\database.sqlite
     ```
   - **Linux / macOS:**
     ```bash
     touch database/database.sqlite
     ```

---

### Choice B: MySQL (Alternative)
If you prefer running MySQL via XAMPP, WAMP, or Docker:

1. Start your MySQL service (e.g., in XAMPP control panel).
2. Create a new database named `roadhealth_ai`:
   ```sql
   CREATE DATABASE roadhealth_ai;
   ```
3. Update your `.env` file with your MySQL credentials:
   ```env
   DB_CONNECTION=mysql
   DB_HOST=127.0.0.1
   DB_PORT=3306
   DB_DATABASE=roadhealth_ai
   DB_USERNAME=root
   DB_PASSWORD=
   ```

---

### 5.2 Run Migrations & Seed Default Accounts
Execute the database migrations and seed default user accounts:
```bash
php artisan migrate --seed
```

*(If prompted: `The SQLite database does not exist: database/database.sqlite. Would you like to create it?`, simply type `yes` and press Enter).*

#### 👤 Default Pre-Seeded Logins
All seeded accounts use the password: `password`

| Role | Email | Password | Dashboard Features |
| :--- | :--- | :--- | :--- |
| **System Admin** | `admin@roadhealth.ai` | `password` | User management, approvals, system oversight |
| **Municipal Officer** | `officer@roadhealth.ai` | `password` | Review AI scans, assign repair orders to staff |
| **Field Maintenance Staff** | `staff@roadhealth.ai` | `password` | View work orders, upload repair progress photos |
| **Citizen** | `citizen@roadhealth.ai` | `password` | Upload road scans, report road defects |

---

### 5.3 Link Public Storage (CRITICAL ⚠️)
RoadHealth AI stores road defect photos in `storage/app/public`. To make these photos viewable in the web browser, create the public storage symlink:
```bash
php artisan storage:link
```
> [!IMPORTANT]
> If you skip `php artisan storage:link`, uploaded road defect photos will show as broken images on the dashboard.

---

## 6. Step 5: Set Up the Python AI Gateway

The AI scanning engine is powered by a Python FastAPI service located in the `python-api/` directory.

1. Open a terminal and navigate to the `python-api` folder:
   ```bash
   cd python-api
   ```

2. Create a Python virtual environment:
   ```bash
   python -m venv venv
   ```

3. Activate the virtual environment:
   - **Windows (PowerShell):**
     ```powershell
     .\venv\Scripts\Activate.ps1
     ```
     *(If you see an execution policy error in PowerShell, run `Set-ExecutionPolicy RemoteSigned -Scope Process` first)*
   - **Windows (Command Prompt):**
     ```cmd
     .\venv\Scripts\activate.bat
     ```
   - **Linux / macOS:**
     ```bash
     source venv/bin/activate
     ```

4. Install the required Python libraries:
   ```bash
   pip install -r requirements.txt
   ```

---

## 7. Step 6: Install Frontend Dependencies

Return to the project root directory (if inside `python-api`, type `cd ..`).

1. Install Node modules:
   ```bash
   npm install
   ```

2. Compile the frontend assets (Vite):
   ```bash
   npm run build
   ```

---

## 8. Step 7: How to Start the Project

RoadHealth AI consists of **two active services** that run concurrently. You will need **two terminal windows**:

### 🖥️ Terminal 1: Laravel Web Application
In the project root directory:
```bash
php artisan serve
```
- **URL**: [http://127.0.0.1:8000](http://127.0.0.1:8000)
- This serves the web interface, dashboards, authentication, and reporting portals.

---

### 🤖 Terminal 2: Python Gemini AI Service
In a new terminal window:
```bash
cd python-api
.\venv\Scripts\activate        # On Mac/Linux: source venv/bin/activate
python main.py
```
- **URL**: [http://127.0.0.1:8001](http://127.0.0.1:8001)
- This handles real-time road image defect detection, ASTM D6433 PCI scoring, and AI chat queries.

---

### 🌐 Open the App in Your Browser
Visit:
```
http://127.0.0.1:8000
```
Click **Login** in the top navigation and use one of the pre-seeded accounts (e.g., `admin@roadhealth.ai` with password `password`).

---

## 9. Step 8: How to Stop the Project

### Graceful Shutdown (Standard Method)
1. In **Terminal 1** (Laravel): Press `Ctrl + C`.
2. In **Terminal 2** (Python API): Press `Ctrl + C`.
3. If prompted with `Terminate batch job (Y/N)?`, type `Y` and press Enter.

---

### Force Stop (If Ports Are Stuck in the Background)
If a terminal was closed without stopping the service, or if you get a `port already in use` error:

#### On Windows:
1. Find and terminate any process on port **8000** (Laravel):
   ```cmd
   netstat -ano | findstr :8000
   taskkill /PID <PID_NUMBER> /F
   ```
2. Find and terminate any process on port **8001** (Python API):
   ```cmd
   netstat -ano | findstr :8001
   taskkill /PID <PID_NUMBER> /F
   ```
*(Replace `<PID_NUMBER>` with the number shown in the rightmost column of `netstat`)*.

#### On Linux / macOS:
```bash
kill -9 $(lsof -t -i:8000)
kill -9 $(lsof -t -i:8001)
```

---

## 10. Troubleshooting & Common Questions

### 1. `GEMINI_API_KEY is not set`
- **Cause**: The API key is missing from `.env`.
- **Solution**: Open `.env` in the root folder and add:
  ```env
  GEMINI_API_KEY="AIzaSyYourActualKeyHere"
  ```
  Restart Terminal 2 (`python main.py`).

### 2. `AI service returned an error` or `cURL error 7: Failed to connect to 127.0.0.1:8001`
- **Cause**: The Python FastAPI service is not running.
- **Solution**: Open Terminal 2, navigate to `python-api/`, activate `venv`, and run `python main.py`. Ensure it outputs `RoadHealth AI - Gemini API Server Running`.

### 3. Uploaded road scan photos show as broken icons
- **Cause**: The Laravel public storage symlink has not been created.
- **Solution**: In the project root, run:
  ```bash
  php artisan storage:link
  ```

### 4. PowerShell says `Activate.ps1 cannot be loaded because running scripts is disabled`
- **Cause**: Windows PowerShell security policy blocks local script execution by default.
- **Solution**: Run this command once in PowerShell:
  ```powershell
  Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope Process
  ```
  Then run `.\venv\Scripts\Activate.ps1` again. Alternatively, use Command Prompt (`cmd.exe`) and run `.\venv\Scripts\activate.bat`.

### 5. `No application encryption key has been specified`
- **Cause**: `php artisan key:generate` was not run after creating `.env`.
- **Solution**: Run:
  ```bash
  php artisan key:generate
  php artisan config:clear
  ```

---

*RoadHealth AI — Developed by Karthik Nadamritham*
