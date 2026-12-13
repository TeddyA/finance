//! `bourso-api`: retrieve BoursoBank accounts and PEA / PEA-PME / CTO holdings,
//! write them as consolidated JSON files, and serve them over a local HTTP API.
//!
//! Usage:
//!   bourso-api sync  [--out DIR]                 log in, write JSON files, exit
//!   bourso-api serve [--out DIR] [--addr ADDR]   log in, write JSON files, serve HTTP
//!
//! Files written to DIR:
//!   accounts.json            every account
//!   investments/pea.json     PEA accounts with their positions
//!   investments/pea-pme.json PEA-PME accounts with their positions
//!   investments/cto.json     CTO accounts with their positions
//!   investments/other.json   trading accounts whose type could not be identified
//!   consolidated.json        accounts + all investments, with a generation timestamp
//!   portfolio.json           flat, LLM-oriented summary (EUR amounts, weights, totals)

use std::{
    path::{Path, PathBuf},
    sync::Arc,
    time::{SystemTime, UNIX_EPOCH},
};

use anyhow::{bail, Context, Result};
use axum::{
    extract::{Path as AxumPath, State},
    http::StatusCode,
    routing::{get, post},
    Json, Router,
};
use bourso_api::{
    account::{Account, AccountKind},
    client::{
        trade::{AccountSummary, PositionSummary, TradingSummaryItem},
        BoursoWebClient,
    },
};
use serde::Serialize;
use tokio::sync::Mutex;
use tracing::info;

use bourso_cli::settings::{get_settings, init_logger};

/// Investment account kinds, as written in `investments/<slug>.json`.
const KINDS: [&str; 4] = ["PEA", "PEA-PME", "CTO", "OTHER"];

/// A trading account with its current holdings.
#[derive(Serialize, Clone, Debug)]
struct Investments {
    /// "PEA", "PEA-PME", "CTO" or "OTHER"
    kind: String,
    account: Account,
    /// Account-level totals (valuation, cash, gain/loss...), when the bank returns them
    summary: Option<AccountSummary>,
    positions: Vec<PositionSummary>,
}

/// Everything retrieved by one sync.
#[derive(Serialize, Clone, Debug)]
struct Snapshot {
    /// Unix time (seconds) when the sync finished
    generated_at: u64,
    accounts: Vec<Account>,
    investments: Vec<Investments>,
}

/// Shared server state. The client is behind a mutex because a sync needs `&client`
/// for many requests and should not overlap with another sync.
struct AppState {
    client: BoursoWebClient,
    out: PathBuf,
    snapshot: Snapshot,
}

type Shared = Arc<Mutex<AppState>>;

fn unix_now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Map an account to its investment kind from its URL segment, falling back to its name.
fn classify(account: &Account) -> &'static str {
    match account.path_kind.as_str() {
        "pea" => return "PEA",
        "pea-pme" | "peapme" => return "PEA-PME",
        // "ord" is the ordinary (non-PEA) trading account, i.e. the CTO
        "cto" | "ord" => return "CTO",
        _ => {}
    }
    // Normalise separators so "PEA_PME", "PEA-PME" and "PEA PME" all match.
    let name: String = account
        .name
        .to_uppercase()
        .chars()
        .map(|c| if c == '_' || c == '-' { ' ' } else { c })
        .collect();
    if name.contains("PEA PME") {
        "PEA-PME"
    } else if name.starts_with("PEA") || name.contains(" PEA") {
        "PEA"
    } else if name.contains("CTO") || name.contains("TITRES") {
        "CTO"
    } else {
        "OTHER"
    }
}

/// Fetch every account, then the holdings of every trading account.
async fn refresh(client: &BoursoWebClient) -> Result<Snapshot> {
    let accounts = client
        .get_accounts(None)
        .await
        .context("Failed to fetch accounts")?;

    let mut investments = Vec::new();
    for account in accounts
        .iter()
        .filter(|a| a.kind == AccountKind::Trading)
    {
        let kind = classify(account);
        let items = client
            .get_trading_summary(account.clone())
            .await
            .with_context(|| format!("Failed to fetch holdings for account {}", account.id))?;
        investments.push(to_investments(account.clone(), kind, items));
    }

    Ok(Snapshot {
        generated_at: unix_now(),
        accounts,
        investments,
    })
}

fn to_investments(account: Account, kind: &str, items: Vec<TradingSummaryItem>) -> Investments {
    let mut summary = None;
    let mut positions = Vec::new();
    for item in items {
        match item.id.as_str() {
            "account" => summary = item.account,
            "positions" => positions.extend(item.positions.unwrap_or_default()),
            _ => {}
        }
    }
    Investments {
        kind: kind.to_string(),
        account,
        summary,
        positions,
    }
}

/// Write the snapshot as JSON files under `out`.
fn write_files(out: &Path, snapshot: &Snapshot) -> Result<()> {
    let investments_dir = out.join("investments");
    std::fs::create_dir_all(&investments_dir)
        .with_context(|| format!("Failed to create {}", investments_dir.display()))?;

    write_json(&out.join("accounts.json"), &snapshot.accounts)?;
    for kind in KINDS {
        let items: Vec<&Investments> = snapshot
            .investments
            .iter()
            .filter(|i| i.kind == kind)
            .collect();
        let file = investments_dir.join(format!("{}.json", kind.to_lowercase()));
        write_json(&file, &items)?;
    }
    write_json(&out.join("consolidated.json"), snapshot)?;
    write_json(&out.join("portfolio.json"), &to_portfolio(snapshot))?;
    Ok(())
}

fn write_json<T: Serialize + ?Sized>(path: &Path, value: &T) -> Result<()> {
    let json = serde_json::to_string_pretty(value).context("Failed to serialize JSON")?;
    std::fs::write(path, json + "\n")
        .with_context(|| format!("Failed to write {}", path.display()))?;
    info!("Wrote {}", path.display());
    Ok(())
}

/// Log in with the saved customer id; ask for the password on the terminal if it is not saved.
async fn connect() -> Result<BoursoWebClient> {
    let settings = get_settings()?;
    let customer_id = settings.customer_id.context(
        "No customer id configured. Run `bourso-cli config --username <customer_id>` first",
    )?;
    let password = match settings.password {
        Some(password) => password,
        None => rpassword::prompt_password("Enter your password: ")
            .context("Failed to read password")?
            .trim()
            .to_string(),
    };
    bourso_cli::login(&customer_id, &password).await
}

fn flag(args: &[String], name: &str) -> Option<String> {
    args.iter()
        .position(|a| a == name)
        .and_then(|i| args.get(i + 1))
        .cloned()
}


// ---- LLM-oriented view ----
//
// `portfolio.json` is a flat, self-describing summary built from the raw snapshot:
// amounts are plain EUR numbers, percentages are plain percent values (5.2 means 5.2%),
// noise (links, UI actions, ISIN, decimals) is dropped, and weights are precomputed.

#[derive(Serialize, Clone, Debug)]
struct Portfolio {
    schema: &'static str,
    description: &'static str,
    generated_at: u64,
    currency: &'static str,
    net_worth_eur: f64,
    investments_value_eur: f64,
    cash_in_investment_accounts_eur: f64,
    cash_and_savings_eur: f64,
    loans_eur: f64,
    total_gain_loss_eur: f64,
    total_contributions_eur: f64,
    investment_accounts: Vec<PortfolioAccount>,
    other_accounts: Vec<OtherAccount>,
}

#[derive(Serialize, Clone, Debug)]
struct PortfolioAccount {
    kind: String,
    name: String,
    id: String,
    value_eur: f64,
    securities_value_eur: f64,
    cash_eur: f64,
    contributions_eur: f64,
    gain_loss_eur: f64,
    gain_loss_pct: f64,
    /// Share of the whole portfolio (all investment accounts)
    weight_pct: f64,
    positions: Vec<PortfolioPosition>,
}

#[derive(Serialize, Clone, Debug)]
struct PortfolioPosition {
    name: String,
    /// Ticker used by the bank (e.g. "1rTCW8"); null for unlisted holdings
    symbol: Option<String>,
    quantity: f64,
    avg_buy_price_eur: f64,
    last_price_eur: f64,
    value_eur: f64,
    gain_loss_eur: f64,
    gain_loss_pct: f64,
    /// Last session change, in percent
    day_change_pct: f64,
    /// Share of the whole portfolio, in percent
    weight_pct: f64,
    /// Share of its own account, in percent
    weight_in_account_pct: f64,
    last_movement_date: Option<String>,
}

#[derive(Serialize, Clone, Debug)]
struct OtherAccount {
    kind: String,
    name: String,
    balance_eur: f64,
}

fn round2(x: f64) -> f64 {
    // `+ 0.0` turns -0.0 into 0.0 so JSON never shows "-0".
    (x * 100.0).round() / 100.0 + 0.0
}

fn pct(part: f64, whole: f64) -> f64 {
    if whole == 0.0 {
        0.0
    } else {
        round2(part / whole * 100.0)
    }
}

/// Build the LLM-oriented view from the raw snapshot.
fn to_portfolio(snapshot: &Snapshot) -> Portfolio {
    // Account balances from the accounts list are in cents.
    let eur = |cents: isize| round2(cents as f64 / 100.0);

    let investments_value: f64 = snapshot
        .investments
        .iter()
        .map(|i| match &i.summary {
            Some(s) => s.total.value,
            None => eur(i.account.balance),
        })
        .sum();

    let mut investment_accounts = Vec::new();
    let mut total_gain = 0.0;
    let mut total_contrib = 0.0;
    let mut cash_in_accounts = 0.0;
    for inv in &snapshot.investments {
        let (value, securities, cash, contrib, gain, gain_pct) = match &inv.summary {
            Some(s) => (
                s.total.value,
                s.valuation.value,
                s.cash.value,
                s.contribution,
                s.gain_loss.value,
                s.gain_loss_percent.value,
            ),
            None => (eur(inv.account.balance), 0.0, 0.0, 0.0, 0.0, 0.0),
        };
        total_gain += gain;
        total_contrib += contrib;
        cash_in_accounts += cash;

        let positions = inv
            .positions
            .iter()
            .map(|p| PortfolioPosition {
                name: p.label.clone(),
                symbol: p.symbol.clone(),
                quantity: p.quantity.value,
                avg_buy_price_eur: round2(p.buying_price.value),
                last_price_eur: round2(p.last.value),
                value_eur: round2(p.amount.value),
                gain_loss_eur: round2(p.gain_loss.value),
                gain_loss_pct: round2(p.gain_loss_percent.value),
                day_change_pct: round2(p.var.value),
                weight_pct: pct(p.amount.value, investments_value),
                weight_in_account_pct: pct(p.amount.value, value),
                last_movement_date: p.last_movement_date.clone(),
            })
            .collect();

        investment_accounts.push(PortfolioAccount {
            kind: inv.kind.clone(),
            name: inv.account.name.clone(),
            id: inv.account.id.clone(),
            value_eur: round2(value),
            securities_value_eur: round2(securities),
            cash_eur: round2(cash),
            contributions_eur: round2(contrib),
            gain_loss_eur: round2(gain),
            gain_loss_pct: round2(gain_pct),
            weight_pct: pct(value, investments_value),
            positions,
        });
    }

    let other_accounts: Vec<OtherAccount> = snapshot
        .accounts
        .iter()
        .filter(|a| a.kind != AccountKind::Trading)
        .map(|a| OtherAccount {
            kind: format!("{:?}", a.kind),
            name: a.name.clone(),
            balance_eur: eur(a.balance),
        })
        .collect();

    let cash_and_savings: f64 = snapshot
        .accounts
        .iter()
        .filter(|a| matches!(a.kind, AccountKind::Banking | AccountKind::Savings))
        .map(|a| eur(a.balance))
        .sum();
    let loans: f64 = snapshot
        .accounts
        .iter()
        .filter(|a| a.kind == AccountKind::Loans)
        .map(|a| eur(a.balance))
        .sum();

    Portfolio {
        schema: "bourso.portfolio.v1",
        description: "Read-only snapshot of BoursoBank accounts. All amounts are EUR. \
            Percentages are plain percent values (5.2 means 5.2%). Investment accounts: \
            PEA (French equity savings plan), PEA-PME (SME variant), CTO (ordinary taxable \
            brokerage). cash_in_investment_accounts is uninvested cash held inside them. \
            Loans are negative. The snapshot is not live: see generated_at (Unix seconds).",
        generated_at: snapshot.generated_at,
        currency: "EUR",
        net_worth_eur: round2(investments_value + cash_and_savings + loans),
        investments_value_eur: round2(investments_value),
        cash_in_investment_accounts_eur: round2(cash_in_accounts),
        cash_and_savings_eur: round2(cash_and_savings),
        loans_eur: round2(loans),
        total_gain_loss_eur: round2(total_gain),
        total_contributions_eur: round2(total_contrib),
        investment_accounts,
        other_accounts,
    }
}

// ---- HTTP handlers ----

async fn list_accounts(State(state): State<Shared>) -> Json<Vec<Account>> {
    Json(state.lock().await.snapshot.accounts.clone())
}

async fn portfolio(State(state): State<Shared>) -> Json<Portfolio> {
    Json(to_portfolio(&state.lock().await.snapshot))
}

async fn list_investments(State(state): State<Shared>) -> Json<Vec<Investments>> {
    Json(state.lock().await.snapshot.investments.clone())
}

async fn investments_of_kind(
    State(state): State<Shared>,
    AxumPath(kind): AxumPath<String>,
) -> Result<Json<Vec<Investments>>, (StatusCode, String)> {
    let wanted = kind.to_uppercase();
    if !KINDS.contains(&wanted.as_str()) {
        return Err((
            StatusCode::NOT_FOUND,
            format!("Unknown kind '{kind}'. Use one of: pea, pea-pme, cto, other"),
        ));
    }
    let state = state.lock().await;
    Ok(Json(
        state
            .snapshot
            .investments
            .iter()
            .filter(|i| i.kind == wanted)
            .cloned()
            .collect(),
    ))
}

/// Re-fetch everything from the bank, rewrite the JSON files, and return the new snapshot.
async fn sync_now(State(state): State<Shared>) -> Result<Json<Snapshot>, (StatusCode, String)> {
    let mut state = state.lock().await;
    let snapshot = refresh(&state.client)
        .await
        .map_err(|e| (StatusCode::BAD_GATEWAY, format!("{e:#}")))?;
    write_files(&state.out, &snapshot).map_err(|e| (StatusCode::INTERNAL_SERVER_ERROR, format!("{e:#}")))?;
    state.snapshot = snapshot.clone();
    Ok(Json(snapshot))
}

#[tokio::main]
async fn main() -> Result<()> {
    init_logger()?;

    let args: Vec<String> = std::env::args().skip(1).collect();
    let command = args.first().map(String::as_str).unwrap_or("");
    let out = PathBuf::from(flag(&args, "--out").unwrap_or_else(|| "data".to_string()));

    match command {
        "sync" => {
            let client = connect().await?;
            let snapshot = refresh(&client).await?;
            write_files(&out, &snapshot)?;
            info!(
                "Synced {} accounts and {} investment accounts",
                snapshot.accounts.len(),
                snapshot.investments.len()
            );
        }
        "serve" => {
            let addr = flag(&args, "--addr").unwrap_or_else(|| "127.0.0.1:8080".to_string());
            let client = connect().await?;
            let snapshot = refresh(&client).await?;
            write_files(&out, &snapshot)?;

            let state: Shared = Arc::new(Mutex::new(AppState {
                client,
                out,
                snapshot,
            }));
            let app = Router::new()
                .route("/health", get(|| async { "ok" }))
                .route("/accounts", get(list_accounts))
                .route("/portfolio", get(portfolio))
                .route("/investments", get(list_investments))
                .route("/investments/{kind}", get(investments_of_kind))
                .route("/sync", post(sync_now))
                .with_state(state);

            let listener = tokio::net::TcpListener::bind(&addr)
                .await
                .with_context(|| format!("Failed to bind {addr}"))?;
            info!("Serving on http://{addr}");
            axum::serve(listener, app).await?;
        }
        _ => bail!(
            "Usage: bourso-api <sync|serve> [--out DIR] [--addr ADDR]\n\
             sync   log in and write the JSON files\n\
             serve  log in, write the JSON files and serve them over HTTP"
        ),
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn acc(path_kind: &str, name: &str) -> Account {
        Account {
            name: name.to_string(),
            path_kind: path_kind.to_string(),
            kind: AccountKind::Trading,
            ..Default::default()
        }
    }

    #[test]
    fn classify_uses_url_segment_first() {
        assert_eq!(classify(&acc("pea", "Whatever")), "PEA");
        assert_eq!(classify(&acc("pea-pme", "Whatever")), "PEA-PME");
        assert_eq!(classify(&acc("cto", "Whatever")), "CTO");
        assert_eq!(classify(&acc("ord", "Whatever")), "CTO");
    }

    #[test]
    fn classify_falls_back_to_name() {
        assert_eq!(classify(&acc("", "PEA DOE")), "PEA");
        assert_eq!(classify(&acc("", "PEA PME DOE")), "PEA-PME");
        assert_eq!(classify(&acc("", "PEA_PME OWNERSURNAME")), "PEA-PME");
        assert_eq!(classify(&acc("", "Compte-titres CTO")), "CTO");
        assert_eq!(classify(&acc("", "Mystery account")), "OTHER");
    }
}

#[cfg(test)]
mod portfolio_tests {
    use super::*;
    use bourso_api::client::trade::SummaryValue;

    fn sv(v: f64) -> SummaryValue {
        SummaryValue { value: v, decimals: 2, currency: Some("EUR".into()) }
    }

    #[test]
    fn portfolio_totals_weights_and_units() {
        let pea = Investments {
            kind: "PEA".into(),
            account: Account { id: "a".into(), name: "PEA".into(), balance: 0, kind: AccountKind::Trading, ..Default::default() },
            summary: Some(AccountSummary {
                total: sv(3000.0), valuation: sv(2000.0), cash: sv(1000.0),
                gain_loss: sv(200.0), gain_loss_percent: sv(10.0), contribution: 2800.0,
                ..Default::default()
            }),
            positions: vec![PositionSummary {
                symbol: Some("1rTCW8".into()), label: "ETF".into(), quantity: sv(10.0),
                amount: sv(2000.0), last: sv(200.0), buying_price: sv(180.0),
                gain_loss: sv(200.0), gain_loss_percent: sv(11.1), var: sv(0.5),
                ..Default::default()
            }],
        };
        let cto = Investments {
            kind: "CTO".into(),
            account: Account { id: "b".into(), name: "CTO".into(), balance: 0, kind: AccountKind::Trading, ..Default::default() },
            summary: Some(AccountSummary { total: sv(1000.0), cash: sv(0.0), contribution: 1000.0, ..Default::default() }),
            positions: vec![],
        };
        let bank = Account { id: "c".into(), name: "BoursoBank".into(), balance: 150000, kind: AccountKind::Banking, ..Default::default() };
        let loan = Account { id: "d".into(), name: "Loan".into(), balance: -9500000, kind: AccountKind::Loans, ..Default::default() };
        let snapshot = Snapshot {
            generated_at: 1,
            accounts: vec![bank, loan],
            investments: vec![pea, cto],
        };

        let p = to_portfolio(&snapshot);
        assert_eq!(p.investments_value_eur, 4000.0);
        assert_eq!(p.cash_in_investment_accounts_eur, 1000.0);
        assert_eq!(p.cash_and_savings_eur, 1500.0);
        assert_eq!(p.loans_eur, -95000.0);
        assert_eq!(p.net_worth_eur, 4000.0 + 1500.0 - 95000.0);
        assert_eq!(p.total_contributions_eur, 3800.0);
        assert_eq!(p.investment_accounts[0].weight_pct, 75.0);
        assert_eq!(p.investment_accounts[0].positions[0].weight_pct, 50.0);
        assert_eq!(p.investment_accounts[0].positions[0].weight_in_account_pct, 66.67);
        assert_eq!(p.other_accounts.len(), 2);
        assert_eq!(p.other_accounts[0].balance_eur, 1500.0);
    }
}
