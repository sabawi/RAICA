"""
Comprehensive Stock Analyzer Tool - Combines real-time data with analysis
This tool provides both current stock data AND comprehensive analysis in one call
"""

import os
import asyncio
import concurrent.futures
import contextvars
import threading
import requests
from typing import Dict, Any, Optional, List
from datetime import datetime, timedelta
import yfinance as yf
import re
import sys
import logging  # module-level: the chart/technical block (execute) references logging.getLogger before
                # the local `import logging` in the outer except — without this it NameErrors → _hist=None

# Add parent directory to path for shared utilities
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from utils.html_generator import create_html_report, html_generator

try:
    from .base_user_tool import BaseUserTool
except ImportError:
    from base_user_tool import BaseUserTool


class _VenvTzdata:
    """Point PYTHONTZPATH at the venv's tzdata while ANY ticker is being fetched.

    The variable belongs to the whole process and tickers now run in parallel, so the first one in sets it
    and the last one out restores it. With each ticker saving and restoring on its own, one that started
    while another was running saved the CHANGED value and "restored" it for good."""

    def __init__(self):
        self._lock = threading.Lock()
        self._users = 0
        self._original = None

    def enter(self):
        import zoneinfo
        from utils.platform import EnvironmentManager
        with self._lock:
            self._users += 1            # counted first: leave() runs even when the set-up below raises
            if self._users == 1:
                self._original = os.environ.get('PYTHONTZPATH')
                EnvironmentManager.setup_tzdata_path()
                zoneinfo.reset_tzpath()

    def leave(self):
        import zoneinfo
        with self._lock:
            self._users -= 1
            if self._users == 0:
                if self._original is None:
                    os.environ.pop('PYTHONTZPATH', None)
                else:
                    os.environ['PYTHONTZPATH'] = self._original
                zoneinfo.reset_tzpath()


_tzdata_from_venv = _VenvTzdata()

_pool = None
_pool_lock = threading.Lock()


def _worker_pool() -> concurrent.futures.ThreadPoolExecutor:
    """The threads that analyze tickers: `stock_analyzer.max_concurrent` of them, shared by all requests."""
    global _pool
    with _pool_lock:
        if _pool is None:
            from utils.config_loader import config_loader
            size = int(config_loader.load_config()['stock_analyzer']['max_concurrent'])
            _pool = concurrent.futures.ThreadPoolExecutor(max_workers=size, thread_name_prefix='stock-analyzer')
        return _pool


def ddgs_working_backends() -> str:
    """v1.0.0.165 — the ddgs text backend string with the DEAD/REDUNDANT ``mullvad_*`` proxies removed.

    ``leta.mullvad.net`` fails DNS resolution in every environment we run (local + live AWS), so the
    default ``backend='auto'`` wastes a connect-timeout on ``mullvad_brave`` + ``mullvad_google`` on
    EVERY search (18 such failures per multi-round DR run on live). They are also redundant — privacy-
    proxy fronts to the same ``google``/``brave`` providers we already query directly, so excluding
    them loses zero coverage. Discovered dynamically from ddgs's own registry so newly-added engines
    are auto-included; falls back to ``'auto'`` (current behavior) if introspection ever fails, so this
    can never regress search. To re-enable mullvad, delete the ``startswith`` filter.
    """
    try:
        from ddgs.engines import ENGINES
        engines = [n for n in ENGINES.get("text", {}) if not n.startswith("mullvad")]
        return ",".join(engines) if engines else "auto"
    except Exception:
        return "auto"


class ComprehensiveStockAnalyzerTool(BaseUserTool):
    """
    A comprehensive stock analysis tool that combines:
    1. Real-time stock data (price, volume, market cap)
    2. Company information and fundamentals
    3. Technical analysis and recommendations
    4. News sentiment analysis
    
    This tool solves the single-tool limitation by providing everything in one call.
    """
    
    def __init__(self):
        super().__init__()
    
    @property
    def name(self) -> str:
        return "comprehensive_stock_analyzer"
    
    @property
    def description(self) -> str:
        # 🚨 PROTECTED: Clean description without aggressive language or conflicts
        # NEVER add emojis, "PRIMARY", "ULTIMATE" or redirections - breaks multi-tool calling
        return "COMPLETE individual stock analysis including real-time data, fundamentals, news analysis, and sentiment for ONE specific ticker (AAPL, MSFT, etc). INCLUDES relevant company news and analysis. IMPORTANT: Use detailed=true parameter when user requests fundamental analysis, DCF valuation, financial ratios, or projections to get full financial statements and comprehensive analysis. Do NOT use for: general market news, market summaries, multiple stocks. This tool provides ALL needed data for single stock analysis."
    
    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "ticker": {
                    "type": "string",
                    "description": "Stock ticker symbol (e.g., 'AAPL', 'MSFT', 'GOOGL', or a class share like 'BRK-B')",
                    "pattern": "^[A-Za-z0-9.\\-]{1,8}$"
                },
                "detailed": {
                    "type": "boolean",
                    "description": "Set to true to include comprehensive financial statements, 20+ financial ratios, DCF intrinsic valuation, and 3-year projections. Use detailed=true when user asks for fundamental analysis, valuation, or financial metrics. detailed=true also produces the ticker's price-history chart, so set it whenever a chart or graph of this ticker is wanted — including when the ticker stands for a sector or index (e.g. a sector ETF).",
                    "default": False
                },
                "analysis_horizon": {
                    "type": "string",
                    "enum": ["long_term", "short_term"],
                    "description": "Set from the USER'S time frame so the technical event sub-charts zoom to the right window: 'long_term' for a multi-quarter / 1-2 year thesis (structural signals like the SMA 50/200 golden/death cross surface), 'short_term' for a <6-month / next-quarter view (recent RSI/MACD/volume events surface). Omit to use the configured default."
                }
            },
            "required": ["ticker"]
        }
    
    def _get_company_news(self, ticker: str, company_name: str) -> List[Dict[str, Any]]:
        """Get recent news about the company using web search"""
        try:
            # Search for recent news about the company
            search_queries = [
                f"{ticker} stock news today",
                f"{company_name} earnings financial news",
                f"{ticker} analyst rating upgrade downgrade"
            ]
            
            all_news = []
            
            for query in search_queries:
                try:
                    # Use DuckDuckGo search to find recent news
                    from ddgs import DDGS
                    ddgs = DDGS()
                    results = ddgs.text(query, max_results=5, backend=ddgs_working_backends())
                    
                    for result in results:
                        # Filter for financial news sources
                        financial_sources = ['yahoo', 'bloomberg', 'reuters', 'marketwatch', 'cnbc', 'benzinga', 'seeking alpha', 'fool']
                        if any(source in result['href'].lower() for source in financial_sources):
                            all_news.append({
                                'title': result['title'],
                                'url': result['href'],
                                'snippet': result['body'],
                                'source': self._extract_source(result['href'])
                            })
                    
                    if len(all_news) >= 10:  # Limit to reasonable number
                        break
                        
                except Exception as e:
                    print(f"Warning: Could not fetch news for query '{query}': {e}")
                    continue
            
            # Remove duplicates and sort by relevance
            unique_news = []
            seen_titles = set()
            for news in all_news:
                if news['title'] not in seen_titles:
                    unique_news.append(news)
                    seen_titles.add(news['title'])
            
            return unique_news[:8]  # Return top 8 news items
            
        except Exception as e:
            print(f"Warning: Could not fetch company news: {e}")
            return []
    
    def _extract_source(self, url: str) -> str:
        """Extract news source from URL"""
        try:
            if 'yahoo' in url:
                return 'Yahoo Finance'
            elif 'bloomberg' in url:
                return 'Bloomberg'
            elif 'reuters' in url:
                return 'Reuters'
            elif 'marketwatch' in url:
                return 'MarketWatch'
            elif 'cnbc' in url:
                return 'CNBC'
            elif 'benzinga' in url:
                return 'Benzinga'
            elif 'fool' in url:
                return 'The Motley Fool'
            elif 'seekingalpha' in url:
                return 'Seeking Alpha'
            else:
                # Extract domain name
                domain = re.search(r'https?://(?:www\.)?([^/]+)', url)
                return domain.group(1).title() if domain else 'Unknown'
        except:
            return 'Unknown'
    
    def _analyze_news_sentiment(self, news_items: List[Dict[str, Any]], ticker: str) -> Dict[str, Any]:
        """Analyze sentiment from news headlines and snippets"""
        if not news_items:
            return {"sentiment": "Neutral", "score": 0, "summary": "No recent news available"}
        
        positive_words = ['buy', 'bullish', 'upgrade', 'beat', 'strong', 'growth', 'profit', 'gain', 'rise', 'surge', 'outperform', 'target', 'positive']
        negative_words = ['sell', 'bearish', 'downgrade', 'miss', 'weak', 'decline', 'loss', 'fall', 'drop', 'underperform', 'negative', 'concern']
        
        sentiment_score = 0
        total_items = 0
        
        for news in news_items:
            text = (news.get('title', '') + ' ' + news.get('snippet', '')).lower()
            
            positive_count = sum(1 for word in positive_words if word in text)
            negative_count = sum(1 for word in negative_words if word in text)
            
            if positive_count > negative_count:
                sentiment_score += 1
            elif negative_count > positive_count:
                sentiment_score -= 1
            
            total_items += 1
        
        if total_items == 0:
            return {"sentiment": "Neutral", "score": 0, "summary": "No news to analyze"}
        
        avg_sentiment = sentiment_score / total_items
        
        if avg_sentiment > 0.3:
            sentiment = "🟢 Positive"
        elif avg_sentiment < -0.3:
            sentiment = "🔴 Negative"
        else:
            sentiment = "🟡 Neutral"
        
        return {
            "sentiment": sentiment,
            "score": round(avg_sentiment, 2),
            "summary": f"Based on {total_items} recent news items"
        }

    def _get_real_time_data(self, ticker: str) -> Dict[str, Any]:
        """Get real-time stock data using yfinance"""
        import logging
        logger = logging.getLogger(__name__)

        try:
            _tzdata_from_venv.enter()
            # v1.0.0.172 — transient Yahoo Finance errors (e.g. quoteSummary "Internal Server Error /
            # Server caught an exception") intermittently hit ONE ticker's .info while the others
            # succeed; with no retry a single blip fails the whole ticker (no data/DCF/chart — the AVGO
            # incident). A bounded, config-driven retry with backoff absorbs it; if it still fails after
            # all attempts we fall through to the existing except → a clear, visible error (never faked).
            from utils.yf_retry import fetch_with_retry
            try:
                from utils.config_loader import config_loader
                _sa = (config_loader.load_config().get('stock_analyzer', {}) or {})
            except Exception:
                _sa = {}
            _attempts = int(_sa.get('fetch_retries', 3))
            _backoff = float(_sa.get('fetch_backoff_seconds', 0.8))

            def _fetch_quote():
                s = yf.Ticker(ticker)
                _info = s.info                     # transient-prone (Yahoo quoteSummary)
                _hist = s.history(period="1d")
                return s, _info, _hist

            stock, info, hist = fetch_with_retry(
                _fetch_quote, attempts=_attempts, backoff_seconds=_backoff,
                label=f"{ticker} yfinance quote fetch", log=logger)

            if hist.empty:
                return {"error": f"No data available for ticker {ticker}"}
            
            current_price = hist['Close'].iloc[-1] if len(hist) > 0 else None
            previous_close = info.get('previousClose', None)
            change = current_price - previous_close if current_price and previous_close else None
            
            return {
                # v1.0.0.159: merge the raw yfinance info dict so the real-time display block
                # (which .get()s camelCase keys like forwardPE, totalRevenue, profitMargins,
                # returnOnEquity, debtToEquity, bookValue, priceToBook, revenueGrowth) actually
                # resolves them instead of showing N/A for every fundamental. The explicit
                # snake_case keys below are kept for the lines that use them; names don't clash
                # (info is camelCase), so the merge is non-destructive.
                **info,
                "current_price": round(current_price, 2) if current_price else "N/A",
                "previous_close": round(previous_close, 2) if previous_close else "N/A",
                "change": round(change, 2) if change else "N/A",
                "change_percent": round((change / previous_close * 100), 2) if change and previous_close else "N/A",
                "volume": info.get('volume', "N/A"),
                "market_cap": info.get('marketCap', "N/A"),
                "company_name": info.get('longName', ticker),
                "sector": info.get('sector', "N/A"),
                "industry": info.get('industry', "N/A"),
                "pe_ratio": info.get('trailingPE', "N/A"),
                "forward_pe": info.get('forwardPE', "N/A"),
                "dividend_yield": info.get('dividendYield', "N/A"),
                "52_week_high": info.get('fiftyTwoWeekHigh', "N/A"),
                "52_week_low": info.get('fiftyTwoWeekLow', "N/A"),
                "beta": info.get('beta', "N/A"),
                "analyst_target": info.get('targetMeanPrice', "N/A"),
                "recommendation": info.get('recommendationMean', "N/A")
            }
        except Exception as e:
            return {"error": f"Failed to fetch data: {str(e)}"}
        finally:
            _tzdata_from_venv.leave()
    
    def _format_dividend_yield(self, data) -> str:
        """Format dividend yield authoritatively.

        v1.0.0.160 — yfinance's ``dividendYield`` is inconsistently populated: for MU it carried ~0.06
        (the payout ratio, not the true ~0.0006 yield), and the old 0.1-threshold heuristic could not
        tell a 6% decimal yield from a mis-populated 0.06, so it printed "6.00%" for MU. Compute the
        yield authoritatively as ``dividendRate / current_price`` when both are available.

        v1.0.0.162 — CORRECT the fallback scale. Verified empirically against the PINNED yfinance
        0.2.65: ``dividendYield`` is a PERCENTAGE NUMBER (AAPL 0.34 → 0.34%, KO 2.54 → 2.54%,
        VZ 6.67 → 6.67%), NOT a 0..1 fraction. The prior code applied ``:.2%`` to it (which ×100),
        so the fallback printed AAPL as "34.00%" and VZ as "667.00%" — 100× too high. Render
        dividendYield as a percent DIRECTLY. Re-verify this contract if yfinance is upgraded off 0.2.65.
        """
        # Backward-compatible path: a bare dividendYield value was passed (pre-v1.0.0.160 call sites).
        # A bare value is the raw yfinance dividendYield → a PERCENTAGE NUMBER (see v1.0.0.162 note).
        if not isinstance(data, dict):
            dy = data
            if dy is None or dy == "N/A":
                return "N/A"
            try:
                if isinstance(dy, (int, float)) and dy > 0:
                    return f"{dy:.2f}%"
            except Exception:
                return str(dy)
            return "N/A"

        dividend_rate = data.get('dividendRate')
        price = data.get('currentPrice') or data.get('current_price')
        yf_yield = data.get('dividendYield')

        # Authoritative: annualized dividend rate / current price
        if dividend_rate and price and price not in ("N/A", None):
            try:
                if float(price) > 0:
                    yield_pct = float(dividend_rate) / float(price)
                    note = "  [computed: dividendRate / price]"
                    # Sanity: a yield > 10% is unusual (often a special/one-off dividend) — flag it
                    if yield_pct > 0.10:
                        note = "  [computed: dividendRate / price — ⚠️ yield >10%, verify it is not a special/one-off dividend]"
                    return f"{yield_pct:.2%}{note}"
            except Exception:
                pass

        # Fallback: yfinance dividendYield. As of the PINNED yfinance 0.2.65 this is a PERCENTAGE
        # NUMBER (e.g. VZ 6.67 → 6.67%), NOT a 0..1 fraction — render it as a percent DIRECTLY; do NOT
        # apply :.2% (that would ×100 and print "667.00%"). Re-verify if yfinance is upgraded off 0.2.65.
        if yf_yield is not None and yf_yield != "N/A":
            try:
                if isinstance(yf_yield, (int, float)) and yf_yield > 0:
                    return f"{yf_yield:.2f}%  [yfinance dividendYield — verify, field is inconsistently populated]"
            except Exception:
                return str(yf_yield)

        return "N/A"

    def _format_large_number(self, number) -> str:
        """Format large numbers safely with commas"""
        if number is None or number == "N/A":
            return "N/A"
        try:
            if isinstance(number, (int, float)):
                return f"{number:,}"
            else:
                return str(number)
        except:
            return str(number)
    
    def _format_change(self, change) -> str:
        """Format change values safely"""
        if change is None or change == "N/A":
            return "N/A"
        try:
            if isinstance(change, (int, float)):
                return f"{change:+.2f}"
            else:
                return str(change)
        except:
            return str(change)
    
    def _format_percentage(self, value) -> str:
        """Format a FRACTION (0..1) as a percent, e.g. yfinance revenueGrowth 0.852 → '85.20%'.

        v1.0.0.164 — yfinance growth/margin fields (revenueGrowth, earningsGrowth, profitMargins,
        returnOnEquity, ...) are fractions, so ``:.2%`` (which ×100) is correct. Do NOT pass values
        that are ALREADY percentage numbers (e.g. a computed change_percent) here — those use
        _format_change.
        """
        if value is None or value == "N/A":
            return "N/A"
        try:
            if isinstance(value, (int, float)):
                return f"{value:.2%}"
            else:
                return str(value)
        except:
            return str(value)

    def _format_debt_to_equity(self, value) -> str:
        """Format yfinance debtToEquity as a ratio. v1.0.0.164 — yfinance returns debtToEquity as a
        PERCENTAGE NUMBER (verified against 0.2.65: NVDA 6.555, AMAT 30.399, AVGO 74.018), i.e. 30.4
        means 0.30x — NOT 30x. Divide by 100 so the display block matches the computed leverage block
        (which reported 0.30x) instead of feeding the LLM a contradictory '30.4'.
        """
        if value is None or value == "N/A":
            return "N/A"
        try:
            if isinstance(value, (int, float)):
                return f"{value/100:.2f}x"
            return str(value)
        except Exception:
            return str(value)
    
    def _convert_to_pdf(self, analysis_text: str, ticker: str) -> bytes:
        """Convert analysis to PDF format using UniversalPDFGenerator"""
        try:
            from ._universal_pdf_generator import UniversalPDFGenerator
            from io import BytesIO
            import tempfile
            import os
            
            # Determine title
            company_name = "Stock Analysis Report"
            if "**Company**:" in analysis_text:
                try:
                    company_line = analysis_text.split("**Company**:")[1].split("\n")[0].strip()
                    company_name = f"{company_line} ({ticker}) - Comprehensive Analysis"
                except:
                    company_name = f"{ticker} - Comprehensive Stock Analysis"
            
            # Create temporary file for PDF generation
            with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tmp_file:
                temp_pdf_path = tmp_file.name
            
            # Use UniversalPDFGenerator for consistent formatting
            generator = UniversalPDFGenerator()
            success = generator.create_pdf(
                title=company_name,
                content=analysis_text,
                output_path=temp_pdf_path,
                subtitle="Investment Analysis & Recommendations",
                metadata=None  # No metadata per user requirements
            )
            
            if not success:
                # Fallback to HTML if PDF generation fails
                print("⚠️ PDF generation failed, falling back to HTML format")
                html_content = self._convert_to_html(analysis_text, ticker)
                # Clean up temp file
                try:
                    os.unlink(temp_pdf_path)
                except:
                    pass
                return html_content.encode('utf-8')
            
            # Read the generated PDF file
            try:
                with open(temp_pdf_path, 'rb') as f:
                    pdf_data = f.read()
                
                # Clean up temp file
                os.unlink(temp_pdf_path)
                
                return pdf_data
                
            except Exception as e:
                print(f"⚠️ Error reading PDF file: {e}")
                # Clean up temp file
                try:
                    os.unlink(temp_pdf_path)
                except:
                    pass
                # Fallback to HTML
                return self._convert_to_html(analysis_text, ticker).encode('utf-8')
                
        except ImportError:
            # If UniversalPDFGenerator is not available, fall back to HTML
            print("⚠️ UniversalPDFGenerator not available, falling back to HTML format")
            return self._convert_to_html(analysis_text, ticker).encode('utf-8')
        except Exception as e:
            print(f"⚠️ PDF conversion failed: {e}, falling back to HTML format")
            return self._convert_to_html(analysis_text, ticker).encode('utf-8')

    def _convert_to_html(self, analysis_text: str, ticker: str) -> str:
        """Convert markdown analysis to properly formatted HTML using shared template"""
        try:
            # Use shared HTML generator
            from utils.html_generator import html_generator
            
            # Extract company name from the analysis
            company_name = "Company Analysis"
            if "**Company**:" in analysis_text:
                company_line = analysis_text.split("**Company**:")[1].split("\n")[0].strip()
                company_name = f"{company_line} ({ticker})"
            
            # Convert markdown-style formatting to HTML content
            html_content = self._format_analysis_content(analysis_text)
            
            # Generate complete HTML using shared template
            return html_generator.generate_html_report(
                content=html_content,
                title=f"{company_name} - Comprehensive Stock Analysis Report",
                header_title=company_name,
                header_subtitle="Comprehensive Stock Analysis Report",
                include_disclaimer=True
            )
            
        except Exception as e:
            print(f"Warning: Shared template failed, using fallback: {e}")
            # Fallback to simple HTML if shared template fails
            return f"""<!DOCTYPE html>
<html>
<head>
    <title>{ticker} Analysis Report</title>
    <style>
        body {{ font-family: Arial, sans-serif; margin: 40px; line-height: 1.6; }}
        pre {{ white-space: pre-wrap; background-color: #f5f5f5; padding: 20px; border-radius: 5px; }}
    </style>
</head>
<body>
    <h1>{ticker} Stock Analysis</h1>
    <pre>{analysis_text}</pre>
</body>
</html>"""
    
    def _format_analysis_content(self, analysis_text: str) -> str:
        """Format analysis text into HTML content for template"""
        try:
            # Convert markdown-style formatting to HTML
            html_content = analysis_text
            
            # Convert headers
            html_content = html_content.replace("🏢 **Company**:", "<h2>🏢 Company Information</h2><p><strong>Company:</strong>")
            html_content = html_content.replace("📊 **CURRENT MARKET DATA**", "<h2>📊 Current Market Data</h2>")
            html_content = html_content.replace("📋 **FUNDAMENTAL ANALYSIS**", "<h2>📋 Fundamental Analysis</h2>")
            html_content = html_content.replace("📈 **TECHNICAL ANALYSIS**", "<h2>📈 Technical Analysis</h2>")
            html_content = html_content.replace("📰 **RECENT FINANCIAL NEWS & ANALYSIS**", "<h2>📰 Recent Financial News & Analysis</h2>")
            html_content = html_content.replace("🎯 **INVESTMENT RECOMMENDATION**:", "<h2>🎯 Investment Recommendation</h2><p><strong>Recommendation:</strong>")
            
            # Convert bold text
            html_content = re.sub(r'\*\*(.*?)\*\*:', r'<strong>\1:</strong>', html_content)
            html_content = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', html_content)
            
            # Convert line breaks to proper HTML with better spacing control
            paragraphs = html_content.split('\n\n')
            html_paragraphs = []
            
            for para in paragraphs:
                if para.strip():
                    # Convert individual lines within paragraphs
                    lines = para.split('\n')
                    formatted_lines = []
                    for line in lines:
                        line = line.strip()
                        if line:
                            if line.startswith(('💰', '📈', '📊', '🏦', '💵', '🎯', '📍', '⏰')):
                                formatted_lines.append(f"<div class='metric'>{line}</div>")
                            elif line.startswith('**') and line.endswith('**'):
                                formatted_lines.append(f"<h3>{line.replace('**', '')}</h3>")
                            elif '**' in line and ':' in line:
                                formatted_lines.append(f"<div class='metric'>{line}</div>")
                            elif line.startswith('<h2>'):
                                # Already processed headers - add as is
                                formatted_lines.append(line)
                            else:
                                # For regular content, don't wrap every line in <p>
                                formatted_lines.append(line)
                    
                    # Wrap the entire paragraph content in a single <p> tag if it's not a header/metric
                    paragraph_content = '\n'.join(formatted_lines)
                    if not any(paragraph_content.startswith(tag) for tag in ['<h2>', '<h3>', '<div class="metric">']):
                        if paragraph_content.strip():
                            html_paragraphs.append(f"<p>{paragraph_content}</p>")
                    else:
                        html_paragraphs.append(paragraph_content)
            
            return '\n'.join(html_paragraphs)
            
        except Exception as e:
            # Return plain text if formatting fails
            return f"<pre>{analysis_text}</pre>"

    def _analyze_data(self, data: Dict[str, Any], ticker: str, news_items: List[Dict[str, Any]], news_sentiment: Dict[str, Any]) -> str:
        """Perform comprehensive analysis of the stock data"""
        if "error" in data:
            return f"❌ Error analyzing {ticker}: {data['error']}"
        
        # Technical Analysis
        current_price = data.get("current_price")
        change = data.get("change")
        change_percent = data.get("change_percent")
        high_52 = data.get("52_week_high")
        low_52 = data.get("52_week_low")
        pe_ratio = data.get("pe_ratio")
        target = data.get("analyst_target")
        
        # Performance Assessment
        performance = "📈 Positive" if isinstance(change, (int, float)) and change > 0 else "📉 Negative" if isinstance(change, (int, float)) and change < 0 else "➡️ Neutral"
        
        # Valuation Assessment
        valuation = "N/A"
        if isinstance(pe_ratio, (int, float)):
            if pe_ratio < 15:
                valuation = "📊 Undervalued"
            elif pe_ratio > 25:
                valuation = "📊 Overvalued"
            else:
                valuation = "📊 Fair Value"
        
        # Position in Range
        range_position = "N/A"
        if isinstance(current_price, (int, float)) and isinstance(high_52, (int, float)) and isinstance(low_52, (int, float)):
            range_percent = ((current_price - low_52) / (high_52 - low_52)) * 100
            if range_percent > 80:
                range_position = f"🔥 Near 52W High ({range_percent:.1f}%)"
            elif range_percent < 20:
                range_position = f"🔥 Near 52W Low ({range_percent:.1f}%)"
            else:
                range_position = f"📊 Mid-range ({range_percent:.1f}%)"
        
        # Investment Recommendation
        recommendation = "HOLD"
        if isinstance(target, (int, float)) and isinstance(current_price, (int, float)):
            upside = ((target - current_price) / current_price) * 100
            if upside > 15:
                recommendation = "🚀 STRONG BUY"
            elif upside > 5:
                recommendation = "✅ BUY"
            elif upside < -15:
                recommendation = "❌ STRONG SELL"
            elif upside < -5:
                recommendation = "⚠️ SELL"
            else:
                recommendation = "➡️ HOLD"
        
        # Format news section (matching get_news_summaries citation format)
        news_section = ""
        if news_items:
            news_section = "\n📰 **RECENT FINANCIAL NEWS & ANALYSIS**\n"
            news_section += f"📊 **Market Sentiment**: {news_sentiment.get('sentiment', 'N/A')} ({news_sentiment.get('summary', '')})\n\n"

            for i, news in enumerate(news_items[:6], 1):  # Show top 6 news items
                news_section += f"───────────────────────────────────────────────────────\n"
                news_section += f"📄 SOURCE: {news['title']}\n"
                news_section += f"🔗 CITATION URL: {news.get('url', 'N/A')}\n"
                news_section += f"📰 Publisher: {news['source']}\n"
                news_section += f"CONTENT: {news['snippet'][:300]}{'...' if len(news['snippet']) > 300 else ''}\n"
                news_section += f"───────────────────────────────────────────────────────\n\n"
        else:
            news_section = "\n📰 **RECENT FINANCIAL NEWS & ANALYSIS**\n⚠️ No recent news available for analysis\n"

        return f"""
🏢 **Company**: {data.get('company_name', ticker)}
🏭 **Sector**: {data.get('sector', 'N/A')} | **Industry**: {data.get('industry', 'N/A')}

📊 **CURRENT MARKET DATA**
💰 **Price**: ${current_price} ({self._format_change(change)} / {self._format_change(change_percent)}%)
📈 **Daily Change**: {performance}
📊 **Volume**: {self._format_large_number(data.get('volume'))} shares
🏦 **Market Cap**: ${self._format_large_number(data.get('market_cap'))}

📋 **FUNDAMENTAL DATA**
📊 **P/E Ratio (Trailing)**: {pe_ratio}
📊 **Forward P/E**: {data.get('forwardPE', 'N/A')} (yfinance next-fiscal-year EPS — may understate true NTM forward P/E for non-calendar fiscal-year stocks)
💵 **Dividend Yield**: {self._format_dividend_yield(data)}
📊 **Beta**: {data.get('beta', 'N/A')}
💰 **Revenue (TTM)**: ${self._format_large_number(data.get('totalRevenue', 'N/A'))}
📈 **Revenue Growth (YoY)**: {self._format_percentage(data.get('revenueGrowth', 'N/A'))}
💡 **Profit Margin**: {self._format_percentage(data.get('profitMargins', 'N/A'))}
🏆 **ROE**: {self._format_percentage(data.get('returnOnEquity', 'N/A'))}
💪 **Debt/Equity**: {self._format_debt_to_equity(data.get('debtToEquity', 'N/A'))}
💰 **Current Ratio**: {data.get('currentRatio', 'N/A')}
🎯 **Book Value**: ${data.get('bookValue', 'N/A')}
📊 **Price/Book**: {data.get('priceToBook', 'N/A')}

📈 **TECHNICAL DATA**
🎯 **52W Range**: ${low_52} - ${high_52}
📍 **Range Position**: {range_position}
🎯 **Analyst Target**: ${target}
📊 **Analyst Recommendation**: {data.get('recommendationMean', 'N/A')}

{news_section}

⏰ **Data Retrieved**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
        """
    
    async def execute(self, **kwargs) -> Dict[str, Any]:
        """Fetch raw financial data for the specified ticker.

        The work is blocking (Yahoo, web search, chart drawing) and takes ~12s a ticker, so it runs in worker
        threads. On the event loop it froze the WHOLE server: on 2026-12-30 twenty tickers in a row left every
        other request and research source waiting for 223 seconds. `stock_analyzer.max_concurrent` bounds how
        many tickers run at once. The context is copied so the caller's chart budget and destination apply."""
        context = contextvars.copy_context()
        return await asyncio.get_running_loop().run_in_executor(
            _worker_pool(), lambda: context.run(self._execute_blocking, **kwargs))

    def _execute_blocking(self, **kwargs) -> Dict[str, Any]:
        try:
            ticker = kwargs.get("ticker", "").upper().strip()
            detailed = kwargs.get("detailed", False)

            if not ticker:
                return {
                    "success": False,
                    "error": "❌ TOOL MISUSE: This tool requires a specific stock ticker symbol (e.g., AAPL, MSFT). For general market news, use web search tools instead.",
                    "result": None
                }

            # Detect if tool is being misused for general market analysis
            # NOTE (v1.0.0.174): "DOW" removed — it is a real ticker (Dow Inc.), not a misuse word. The rest
            # resolve to no yfinance data so they stay as clean misuse guards. ("INDEX" is kept: it resolves
            # to an obscure ETF, so guarding it avoids a surprising wrong analysis.) Full removal of this
            # hardcoded list is deferred to the finance-hardening audit (fetch-decides, done deliberately).
            general_market_tickers = ["MARKET", "NEWS", "GENERAL", "STOCK", "STOCKS", "INDEX", "SP500", "NASDAQ"]
            if ticker.upper() in general_market_tickers:
                return {
                    "success": False,
                    "error": f"❌ TOOL MISUSE: '{ticker}' is not a valid individual stock ticker. This tool analyzes specific companies only (AAPL, MSFT, etc). For general market news, use web search instead.",
                    "result": None
                }

            # Sanity-only guard (v1.0.0.174): do NOT hard-reject on character class. `isalpha()` wrongly
            # rejected every legitimate class-share / dual-listing symbol (BRK-B, BF-B, BRK.B, HEI-A) and
            # silently dropped it from the analysis (the BRK-B mixed-basket finding). A ticker is just a
            # short single token — let the DATA decide validity: _get_real_time_data returns a clear
            # "No data available for {ticker}" error for a well-formed-but-unknown symbol, which execute()
            # surfaces transparently (no silent drop, no hardcoded allow/deny list).
            if " " in ticker or len(ticker) > 8:
                return {
                    "success": False,
                    "error": f"❌ INVALID TICKER: '{ticker}' is not a single stock symbol. Pass one ticker (e.g. AAPL, BRK-B).",
                    "result": None
                }

            # Get real-time data
            real_time_data = self._get_real_time_data(ticker)

            if "error" in real_time_data:
                return {
                    "success": False,
                    "error": real_time_data["error"],
                    "result": None
                }

            # Get company news and sentiment analysis
            company_name = real_time_data.get('company_name', ticker)
            news_items = self._get_company_news(ticker, company_name)
            news_sentiment = self._analyze_news_sentiment(news_items, ticker)

            # Generate basic analysis
            raw_data_report = self._analyze_data(real_time_data, ticker, news_items, news_sentiment)

            # Check if detailed analysis is requested AND enabled
            if detailed:
                from config.feature_flags import FeatureFlags

                if FeatureFlags.ENABLE_DETAILED_ANALYSIS:
                    try:
                        # Import detailed analysis utilities
                        from utils.financial_statements_extractor import FinancialStatementsExtractor
                        from utils.financial_ratio_calculator import FinancialRatioCalculator
                        from utils.dcf_calculator import DCFCalculator
                        from utils.projection_engine import ProjectionEngine
                        from utils.analyst_estimates import AnalystEstimates
                        from utils.technical_indicators import TechnicalIndicators

                        detailed_output = []

                        # Extract financial statements
                        if FeatureFlags.DETAILED_ANALYSIS_FINANCIAL_STATEMENTS:
                            extractor = FinancialStatementsExtractor()
                            financials = extractor.extract_financials(ticker)
                            if financials:
                                detailed_output.append(extractor.format_for_llm(financials, ticker))

                        # Calculate financial ratios
                        if FeatureFlags.DETAILED_ANALYSIS_FINANCIAL_RATIOS:
                            ratio_calc = FinancialRatioCalculator()
                            ratios = ratio_calc.calculate_all_ratios(financials, real_time_data)
                            detailed_output.append(ratio_calc.format_ratios_for_llm(ratios, ticker))

                        # Analyst consensus computed ONCE here (v1.0.0.176) — its FORWARD growth feeds the
                        # DCF stage-1 growth median, and the full object is reused by the analyst block below
                        # (no double fetch). Graceful: on any failure the DCF simply omits the analyst signal.
                        _analyst_estimates, _analyst_g = None, None
                        try:
                            _ainfo = (financials or {}).get('ticker_info') or real_time_data
                            _analyst_estimates = AnalystEstimates().get_estimates(ticker, ticker_info=_ainfo)
                            _g = _analyst_estimates.get('fwd_eps_growth_pct')
                            if _g is not None:
                                _analyst_g = float(_g) / 100.0   # percent → fraction for the DCF
                        except Exception:
                            _analyst_estimates, _analyst_g = None, None

                        # Calculate DCF valuation (stage-1 growth median-blends the analyst forward growth)
                        if FeatureFlags.DETAILED_ANALYSIS_DCF_VALUATION:
                            dcf_calc = DCFCalculator()
                            dcf_result = dcf_calc.calculate_intrinsic_value(ticker, financials, real_time_data,
                                                                           analyst_growth=_analyst_g)
                            detailed_output.append(dcf_calc.format_dcf_for_llm(dcf_result, ticker))

                        # Generate projections
                        if FeatureFlags.DETAILED_ANALYSIS_PROJECTIONS:
                            projector = ProjectionEngine()
                            # SI-022: pass the analyst consensus already fetched above for the
                            # DCF. Without it the projections extrapolated a capped historical
                            # CAGR with NO forward signal while the DCF beside them blended one,
                            # so the same report printed two disagreeing growth rates.
                            projections = projector.generate_projections(
                                ticker, financials, analyst_estimates=_analyst_estimates)
                            detailed_output.append(projector.format_projections_for_llm(projections, ticker))

                        # v1.0.0.166 — real analyst CONSENSUS (yfinance): price targets, recommendation
                        # distribution, forward EPS/revenue estimates. Distinct from the RAICA historical-CAGR
                        # projections above, and reliable (not web-scraped → survives search rate-limiting).
                        if getattr(FeatureFlags, 'DETAILED_ANALYSIS_ANALYST_ESTIMATES', True):
                            analyst = AnalystEstimates()
                            # reuse the consensus already fetched for the DCF (no second network call)
                            estimates = _analyst_estimates if _analyst_estimates is not None else \
                                analyst.get_estimates(ticker, ticker_info=(financials or {}).get('ticker_info') or real_time_data)
                            detailed_output.append(analyst.format_for_llm(estimates, ticker))

                        # v1.0.0.168 — technical indicators (pandas-ta-classic): trend (SMA50/200 + cross),
                        # momentum (RSI/MACD), ADX, volatility (ATR/realized), 52-wk position, 1/3/6/12-mo
                        # returns. Objective values/states for the LLM — no hardcoded buy/sell signals.
                        if getattr(FeatureFlags, 'DETAILED_ANALYSIS_TECHNICAL', True):
                            technicals = TechnicalIndicators()
                            # Fetch ~2y history ONCE and share it with the indicators AND the chart, so the
                            # 200-day SMA is warmed up across the display window and we don't double-fetch.
                            # P1 (v1.0.0.173): retry the transient-prone history fetch (shared bounded retry).
                            try:
                                from utils.yf_retry import configured_fetch
                                _hist = configured_fetch(
                                    lambda: yf.Ticker(ticker).history(period="2y", interval="1d"),
                                    label=f"{ticker} 2y history (chart)", log=logging.getLogger(__name__))
                            except Exception:
                                _hist = None
                            tech = technicals.get_indicators(ticker, history=_hist)
                            tech_block = technicals.format_for_llm(tech, ticker)
                            # Anti-fabrication caveat travelling WITH the data (both standard + DR paths):
                            # these are CURRENT-snapshot indicator values + DATED events only. Observed
                            # (AVGO, 2026-07): the writer invented volume history, prior support/resistance
                            # levels and multi-week RSI history the analyzer never returned. Name what is
                            # absent so synthesis doesn't fill the gap with confident guesses.
                            tech_block += (
                                "\n\nGROUNDING — the above are POINT-IN-TIME indicator values and the listed "
                                "DATED events ONLY. This analyzer does NOT provide historical volume trends, "
                                "prior support/resistance price levels/zones, multi-week RSI/MACD history, or "
                                "past daily prices. Do NOT state any of those as fact; if needed, say the data "
                                "isn't available. Labelled forward-looking opinion is fine; invented history is not.")
                            # v1.0.0.170/.171 — inline chart card (Option B Phase 3, flag-gated): generate the
                            # main technical chart, publish it (to NewX, or RAICA's own store for a caller it hosts), and PREPEND a [[chart:...]] marker so the
                            # synthesis can place it in the technical section. get_or_publish_chart adds a
                            # same-window cache + per-response cap (deferred render → a cache hit skips it).
                            # Fully graceful — any failure (disabled / capped / gen / upload) → no marker.
                            try:
                                from utils.chart_publisher import charts_enabled, get_or_publish_chart, chart_display_days
                                if charts_enabled() and _hist is not None and tech_block:
                                    from utils.chart_generator import generate_main_chart
                                    _days = chart_display_days()
                                    _url = get_or_publish_chart(
                                        ticker, _days,
                                        lambda: generate_main_chart(ticker, _hist, display_days=_days))
                                    if _url:
                                        _cap = (f"{ticker} — daily technical chart (candles, SMA 50/200, "
                                                "volume, RSI/MACD/ADX)")
                                        tech_block = f'[[chart:{_url}|align=center|caption="{_cap}"]]\n\n' + tech_block
                                        logging.getLogger(__name__).info(f"🖼️ chart marker EMITTED for {ticker}: {_url}")
                                    else:
                                        logging.getLogger(__name__).info(
                                            f"🖼️ chart NOT emitted for {ticker} (enabled={charts_enabled()}, "
                                            f"hist_rows={0 if _hist is None else len(_hist)}, url={_url})")
                            except Exception as _cerr:
                                logging.getLogger(__name__).info(f"chart card skipped for {ticker}: {_cerr}")

                            # Phase 5 — event-anchored technical sub-charts: detect DATED events, render each
                            # ZOOMED to its occurrence, and emit alternating-float [[chart:...]] markers plus an
                            # OBJECTIVE dated-event list, so synthesis can place each in the section discussing
                            # that indicator (text↔chart bound to the same occurrence). Category (long/short) is
                            # LLM-set via analysis_horizon; selection/zoom are config-driven. Fully graceful.
                            try:
                                from utils.chart_publisher import charts_enabled, get_or_publish_chart, chart_display_days
                                if charts_enabled() and _hist is not None and tech_block:
                                    from utils.technical_events import (detect_events, detection_cfg,
                                                                        default_category, event_label,
                                                                        select_featured_events)
                                    from utils.chart_generator import generate_event_chart
                                    _horizon = (kwargs.get("analysis_horizon") or "").strip().lower() or default_category()
                                    _events = detect_events(_hist, category=_horizon)
                                    if _events:
                                        _detcfg = detection_cfg()
                                        _maxsub = int(_detcfg.get("max_subcharts_per_stock", 3))
                                        _width = int(_detcfg.get("subchart_width_px", 500))
                                        # Feature ONE card per indicator family (no duplicate MACD cards),
                                        # guaranteeing the structural SMA trend-regime cross when present, then
                                        # filling by recency (config: subchart_priority_families). Chronological.
                                        _featured = select_featured_events(
                                            _events, _maxsub, _detcfg.get("subchart_priority_families"))
                                        _markers = []
                                        for _i, _ev in enumerate(_featured):
                                            _u = get_or_publish_chart(
                                                ticker, chart_display_days(),
                                                (lambda ev=_ev: generate_event_chart(ticker, _hist, ev, category=_horizon)),
                                                variant=f"{_ev['type']}_{_ev['date']}")
                                            if _u:
                                                _align = "left" if _i % 2 == 0 else "right"
                                                _markers.append(
                                                    f'[[chart:{_u}|align={_align}|caption="{ticker} — {event_label(_ev)}"|w={_width}]]')
                                        if _markers:
                                            tech_block += ("\n\nKEY TECHNICAL EVENTS (objective dated states computed by "
                                                           "RAICA; each has a matching zoomed chart below):\n")
                                            tech_block += "\n".join(f"  • {event_label(_e)}" for _e in _featured)
                                            tech_block += "\n\n" + "\n\n".join(_markers)
                                            logging.getLogger(__name__).info(
                                                f"🖼️ {len(_markers)} event sub-chart(s) EMITTED for {ticker} ({_horizon})")
                            except Exception as _eerr:
                                logging.getLogger(__name__).info(f"event sub-charts skipped for {ticker}: {_eerr}")

                            detailed_output.append(tech_block)

                        # Append detailed analysis to basic report
                        if detailed_output:
                            raw_data_report += "\n\n" + "\n".join(detailed_output)

                    except Exception as e:
                        # Graceful degradation - if detailed analysis fails, just log and continue.
                        # NOTE: do NOT `import logging` here — a function-local import makes `logging`
                        # local to the ENTIRE execute() scope, causing UnboundLocalError at the earlier
                        # chart-history fetch. Use the module-level `import logging` instead.
                        logger = logging.getLogger(__name__)
                        logger.warning(f"Detailed analysis failed for {ticker}: {e}")
                        raw_data_report += f"\n\n⚠️ **Note**: Detailed analysis partially unavailable - {str(e)}"

            return {
                "success": True,
                "result": raw_data_report,
                "error": None
            }

        except Exception as e:
            return {
                "success": False,
                "error": f"Stock data retrieval failed: {str(e)}",
                "result": None
            }


# Register the tool
def get_user_tool():
    """Factory function to create tool instance"""
    return ComprehensiveStockAnalyzerTool()


if __name__ == "__main__":
    # Test the tool
    tool = ComprehensiveStockAnalyzerTool()
    print(f"Tool: {tool.name}")
    print(f"Description: {tool.description}")
    print("Parameters:", tool.parameters)