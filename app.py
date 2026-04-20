from flask import Flask, render_template, jsonify, request
from flask_cors import CORS
import pandas as pd
import numpy as np
from datetime import datetime
from dateutil.relativedelta import relativedelta
import os
import threading

app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": "*"}})

# Paths
RAW_FILE = os.path.join(app.root_path, 'Raw - EDW New.xlsx')
QUERY_FILE = os.path.join(app.root_path, 'Query.xlsx')

# Global cache
_cached_df = None
_cached_mtime = None
_loading = False
_last_error = None


def _empty_payload(message="No data found."):
    return {
        "kpi": "0",
        "raw_total": 0,
        "filters": {
            "years": [],
            "months": [],
            "customs": ['Combo', 'DG', 'LG', 'Other Model']
        },
        "activation_table": {
            "Different Device Used": 0,
            "New Installation": 0,
            "Reactivation": 0
        },
        "monthly_table": [],
        "chart_labels": [],
        "chart_datasets": {
            "Different Device Used": [],
            "New Installation": [],
            "Reactivation": []
        },
        "warning": message
    }


def _read_query_file():
    """Read Query.xlsx robustly (fallback to first sheet when 'Data' is missing)."""
    wanted = {'KID', 'CPE', 'ONT', 'Date', 'KARAMA_ID', 'New CPE', 'New ONT', 'DATE_'}
    usecols = lambda c: c in wanted
    try:
        return pd.read_excel(QUERY_FILE, sheet_name='Data', usecols=usecols, engine='openpyxl')
    except ValueError:
        print("[WARNING] 'Data' sheet not found in Query.xlsx. Falling back to first sheet.")
        return pd.read_excel(QUERY_FILE, usecols=usecols, engine='openpyxl')

def process_data_sources():
    """Read both Query.xlsx (history) and Raw - EDW New.xlsx, combine, and calculate logic."""
    print(f"[INFO] Initializing Data Loading Pipeline...")
    
    # 1. Load Historical Data (Query.xlsx)
    if os.path.exists(QUERY_FILE):
        print(f"[INFO] Reading Historical Data (Query.xlsx)...")
        # Columns: KID, MSISDN, CPE, ONT, Date
        query_df = _read_query_file()
        query_df = query_df.rename(columns={
            'KID': 'KARAMA_ID',
            'CPE': 'New CPE',
            'ONT': 'New ONT',
            'Date': 'DATE_'
        })
        # Keep only necessary columns for logic
        query_cols = ['KARAMA_ID', 'New CPE', 'New ONT', 'DATE_']
        query_df = query_df[[c for c in query_cols if c in query_df.columns]]
    else:
        print(f"[WARNING] Query.xlsx not found at {QUERY_FILE}")
        query_df = pd.DataFrame()

    # 2. Load New Data (Raw - EDW New.xlsx)
    if os.path.exists(RAW_FILE):
        print(f"[INFO] Reading New Data (Raw - EDW New.xlsx)...")
        wanted = {'KARAMA_ID', 'New CPE', 'New ONT', 'DATE_'}
        raw_df = pd.read_excel(RAW_FILE, usecols=lambda c: c in wanted, engine='openpyxl')
        raw_cols = ['KARAMA_ID', 'New CPE', 'New ONT', 'DATE_']
        raw_df = raw_df[[c for c in raw_cols if c in raw_df.columns]]
    else:
        print(f"[ERROR] Raw - EDW New.xlsx not found at {RAW_FILE}")
        raw_df = pd.DataFrame()

    if query_df.empty and raw_df.empty:
        return pd.DataFrame()

    # 3. Combine and Clean
    print(f"[INFO] Merging {len(query_df)} historical rows and {len(raw_df)} new rows...")
    df = pd.concat([query_df, raw_df]).drop_duplicates().reset_index(drop=True)

    required_cols = ['KARAMA_ID', 'New CPE', 'New ONT', 'DATE_']
    for col in required_cols:
        if col not in df.columns:
            df[col] = np.nan
    
    df['DATE_'] = pd.to_datetime(df['DATE_'], errors='coerce')
    df = df.dropna(subset=['DATE_'])

    if df.empty:
        return pd.DataFrame()
    
    # Normalize IDs
    df['KARAMA_ID'] = df['KARAMA_ID'].astype(str).str.strip().str.replace('.0', '', regex=False)
    
    # Serial Number definition for history comparison
    # We use a combined string of CPE|ONT to track "Different Device"
    df['Serial_Number'] = (
        df['New CPE'].fillna('').astype(str).str.strip() + 
        '|' + 
        df['New ONT'].fillna('').astype(str).str.strip()
    )

    # 4. Custom Category Logic (LG, DG, COMBO)
    # Rules: LG (48...), DG (21...), COMBO (...CPE or high priority)
    cpe_upper = df['New CPE'].fillna('').astype(str).str.strip().str.upper()
    ont_upper = df['New ONT'].fillna('').astype(str).str.strip().str.upper()
    
    df['Custom'] = 'Other Model'
    # Startswith 21 -> DG
    df.loc[cpe_upper.str.startswith('21') | ont_upper.str.startswith('21'), 'Custom'] = 'DG'
    # Startswith 48 -> LG
    df.loc[cpe_upper.str.startswith('48') | ont_upper.str.startswith('48'), 'Custom'] = 'LG'
    # Endswith CPE -> Combo (Highest Priority)
    df.loc[cpe_upper.str.endswith('CPE'), 'Custom'] = 'Combo'

    # 5. Activation Type Logic (longitudinal)
    print(f"[INFO] Calculating Activation Types across full history...")
    df = df.sort_values(by=['KARAMA_ID', 'DATE_']).reset_index(drop=True)
    
    prev_karama = df['KARAMA_ID'].shift(1)
    prev_sn = df['Serial_Number'].shift(1)
    
    same_karama = (df['KARAMA_ID'] == prev_karama)
    same_sn = (df['Serial_Number'] == prev_sn)
    
    df['Type of Activation'] = 'New Installation'
    # Same ID + Same SN = Reactivation
    df.loc[same_karama & same_sn, 'Type of Activation'] = 'Reactivation'
    # Same ID + Diff SN = Different Device Used
    df.loc[same_karama & ~same_sn, 'Type of Activation'] = 'Different Device Used'
    
    # Add time dimensions
    df['Month Name'] = df['DATE_'].dt.strftime('%B')
    df['Year'] = df['DATE_'].dt.year
    df['Month_Order'] = df['DATE_'].dt.month
    
    print(f"[INFO] Pipeline Complete. Total Rows: {len(df)}")
    return df


def _refresh_cache():
    global _cached_df, _cached_mtime, _loading, _last_error
    try:
        df = process_data_sources()
        mtime_raw = os.path.getmtime(RAW_FILE) if os.path.exists(RAW_FILE) else 0
        mtime_query = os.path.getmtime(QUERY_FILE) if os.path.exists(QUERY_FILE) else 0
        _cached_df = df
        _cached_mtime = mtime_raw + mtime_query
        _last_error = None
    except Exception as e:
        _last_error = str(e)
        raise
    finally:
        _loading = False


def _ensure_cache_async():
    global _loading
    if _loading:
        return
    _loading = True
    threading.Thread(target=_refresh_cache, daemon=True).start()


def load_and_process_data():
    global _cached_df, _cached_mtime, _loading
    
    # Check modification time of BOTH files
    mtime_raw = os.path.getmtime(RAW_FILE) if os.path.exists(RAW_FILE) else 0
    mtime_query = os.path.getmtime(QUERY_FILE) if os.path.exists(QUERY_FILE) else 0
    total_mtime = mtime_raw + mtime_query

    if _cached_df is not None and _cached_mtime == total_mtime:
        return _cached_df.copy()
    
    if _loading:
        return None

    _ensure_cache_async()
    return None

@app.route('/')
def dashboard():
    return render_template('index.html')

@app.route('/api/data', methods=['GET', 'POST'])
def get_data():
    try:
        df = load_and_process_data()
        if df is None:
            msg = "Data is loading on server. Please refresh in 20-60 seconds."
            if _last_error:
                msg = f"Previous load failed: {_last_error}"
            return jsonify(_empty_payload(msg))

        if df.empty:
            return jsonify(_empty_payload("No data found. Check uploaded Excel files and sheet/column names."))
            
        # Get base last 6 months filter from the RAW file's month range
        # Usually we want the most recent 6 months available in the entire set
        max_date = df['DATE_'].max()
        six_months_ago = max_date.replace(day=1) - relativedelta(months=5)
        df_filtered = df[(df['DATE_'] >= six_months_ago) & (df['DATE_'] <= max_date)].copy()
        
        # Slicer options based on the filtered timeframe
        years = sorted(df_filtered['Year'].dropna().unique().tolist())
        all_months_df = df_filtered[['Month Name', 'Month_Order']].drop_duplicates().sort_values('Month_Order')
        months = all_months_df['Month Name'].tolist()
        customs = ['Combo', 'DG', 'LG', 'Other Model']
        
        # Apply Filters
        if request.method == 'POST':
            req = request.get_json() or {}
            
            req_year = req.get('year')
            req_months = req.get('months', [])
            req_customs = req.get('customs', [])
            
            if req_year and req_year != 'All':
                df_filtered = df_filtered[df_filtered['Year'] == int(req_year)]
            if req_months and len(req_months) > 0:
                df_filtered = df_filtered[df_filtered['Month Name'].isin(req_months)]
            if req_customs and len(req_customs) > 0:
                df_filtered = df_filtered[df_filtered['Custom'].isin(req_customs)]
                
        # Aggregate
        total_activations = len(df_filtered)
        if total_activations > 1000:
            kpi_text = f"{total_activations / 1000:.3f}K"
        else:
            kpi_text = str(total_activations)
            
        act_counts = df_filtered['Type of Activation'].value_counts()
        activation_table = {
            "Different Device Used": int(act_counts.get("Different Device Used", 0)),
            "New Installation": int(act_counts.get("New Installation", 0)),
            "Reactivation": int(act_counts.get("Reactivation", 0))
        }

        # Monthly Total Table - Group by Year first to ensure 2025 comes before 2026
        month_totals = df_filtered.groupby(['Year', 'Month_Order', 'Month Name']).size().sort_index()
        
        monthly_table = []
        chart_labels = []
        chart_datasets = {
            "Different Device Used": [],
            "New Installation": [],
            "Reactivation": []
        }
        
        for (y, mo, m), t in month_totals.items():
            monthly_table.append({"month": m, "total": int(t)})
            chart_labels.append(m)
            # Filter by both month and year to get correct counts for cross-year duplicate months
            month_df = df_filtered[(df_filtered['Month Name'] == m) & (df_filtered['Year'] == y)]
            c = month_df['Type of Activation'].value_counts()
            chart_datasets["Different Device Used"].append(int(c.get("Different Device Used", 0)))
            chart_datasets["New Installation"].append(int(c.get("New Installation", 0)))
            chart_datasets["Reactivation"].append(int(c.get("Reactivation", 0)))
        
        return jsonify({
            "kpi": kpi_text,
            "raw_total": total_activations,
            "filters": {
                "years": [int(y) for y in years],
                "months": months,
                "customs": customs
            },
            "activation_table": activation_table,
            "monthly_table": monthly_table,
            "chart_labels": chart_labels,
            "chart_datasets": chart_datasets
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(_empty_payload(f"Backend error: {str(e)}"))

def preload():
    print("[INFO] Pre-loading historical and new data...")
    _ensure_cache_async()
    print("[INFO] Data Pipeline Ready.")

# Warm cache for production (e.g., gunicorn) without blocking startup.
if __name__ != '__main__':
    threading.Thread(target=preload, daemon=True).start()

if __name__ == '__main__':
    preload()
    app.run(debug=True, port=5000, use_reloader=False)
