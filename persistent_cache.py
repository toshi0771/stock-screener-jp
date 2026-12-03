"""
永続キャッシュモジュール

GitHub Actionsのキャッシュ機能と連携して、株価データを永続化します。
差分更新に対応し、銘柄コードのみをキーとして効率的にキャッシュします。
"""

import os
import pickle
import logging
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional, Tuple
import pandas as pd

logger = logging.getLogger(__name__)


class PersistentPriceCache:
    """
    ファイルベースの永続株価データキャッシュ（差分更新対応）
    
    GitHub Actionsのキャッシュ機能と連携して、
    株価データをファイルシステムに保存・読み込みします。
    
    キャッシュキーは銘柄コードのみとし、差分更新に対応します。
    """
    
    def __init__(self, cache_dir: str = "~/.cache/stock_prices"):
        """
        Args:
            cache_dir: キャッシュディレクトリのパス
        """
        self.cache_dir = Path(cache_dir).expanduser()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        
        self.hits = 0
        self.misses = 0
        
        logger.info(f"永続キャッシュ初期化: {self.cache_dir}")
    
    def _get_cache_path(self, stock_code: str) -> Path:
        """
        キャッシュファイルのパスを取得
        
        Args:
            stock_code: 銘柄コード
        
        Returns:
            キャッシュファイルのパス
        """
          # yfinanceの一括取得は4桁コード("7203")、銘柄一覧は5桁コード("72030")で
        # 来るため、別ファイルに保存されて一括更新が効かなくなっていた。
        # 4桁数字は5桁("7203"→"72030")にそろえて同じファイルを使う。
        code = str(stock_code).strip()
        if len(code) == 4 and code.isdigit():
            code = code + "0"
        return self.cache_dir / f"{code}.pkl"  
    def _load_cache_data(self, cache_path: Path) -> Optional[Tuple[pd.DataFrame, str]]:
        """
        キャッシュファイルからデータと最終更新日を読み込む
        
        Args:
            cache_path: キャッシュファイルのパス
        
        Returns:
            (DataFrame, 最終更新日YYYYMMDD)のタプル、失敗時はNone
        """
        if not cache_path.exists():
            return None
        
        try:
            with open(cache_path, 'rb') as f:
                data = pickle.load(f)
            
            # 新形式: {'df': DataFrame, 'last_date': 'YYYYMMDD'}
            if isinstance(data, dict) and 'df' in data and 'last_date' in data:
                return data['df'], data['last_date']
            
            # 旧形式（互換性のため）: DataFrameのみ
            if isinstance(data, pd.DataFrame):
                # DataFrameから最終日付を取得
                if 'Date' in data.columns and len(data) > 0:
                    last_date = pd.to_datetime(data['Date'].iloc[-1]).strftime('%Y%m%d')
                    return data, last_date
                else:
                    return None
            
            return None
        
        except Exception as e:
            logger.warning(f"キャッシュ読み込みエラー [{cache_path.name}]: {e}")
            return None
    
    def _save_cache_data(self, cache_path: Path, df: pd.DataFrame, last_date: str) -> bool:
        """
        データと最終更新日をキャッシュファイルに保存
        
        Args:
            cache_path: キャッシュファイルのパス
            df: 保存するDataFrame
            last_date: 最終更新日（YYYYMMDD）
        
        Returns:
            成功したらTrue
        """
        try:
            data = {
                'df': df,
                'last_date': last_date
            }
            
            with open(cache_path, 'wb') as f:
                pickle.dump(data, f)
            
            logger.debug(f"キャッシュ保存: {cache_path.name} (最終日: {last_date})")
            return True
        
        except Exception as e:
            logger.warning(f"キャッシュ保存エラー [{cache_path.name}]: {e}")
            return False
    
    async def get_or_fetch_incremental(
        self,
        stock_code: str,
        start_date: str,
        end_date: str,
        fetch_func,
        max_age_days: int = 30
    ) -> Optional[pd.DataFrame]:
        """
        キャッシュを確認し、不足分だけAPIから取得して差分マージする。

        これまでは「キャッシュが要求日と完全一致しなければ丸ごと再取得」
        だったため、370日分など広い期間を毎回取得し直しており、
        実行時間が4時間を超える原因になっていた。
        キャッシュの末尾から不足している日数分だけを取得するよう変更する。

        Args:
            stock_code: 銘柄コード
            start_date: 開始日（YYYYMMDD）
            end_date: 終了日（YYYYMMDD）
            fetch_func: async def fetch_func(from_date: str, to_date: str) -> Optional[pd.DataFrame]
                        （session・codeは呼び出し側でクロージャに束縛して渡す）
            max_age_days: これより古いキャッシュは差分更新せず全期間再取得する

        Returns:
            要求期間のDataFrame、取得できなければNone
        """
        cache_path = self._get_cache_path(stock_code)
        result = self._load_cache_data(cache_path)

        start_dt = pd.to_datetime(start_date, format='%Y%m%d')
        end_dt = pd.to_datetime(end_date, format='%Y%m%d')

        if result is None:
            # キャッシュなし → 全期間を取得するしかない
            self.misses += 1
            df = await fetch_func(start_date, end_date)
            if df is not None and not df.empty:
                await self.set(stock_code, start_date, end_date, df)
            return df

        existing_df, last_date = result

        # あまりに古いキャッシュ（差分更新の意味が薄い）は全期間再取得
        try:
            last_update = datetime.strptime(last_date, '%Y%m%d')
            age = datetime.now() - last_update
            if age.days > max_age_days:
                logger.debug(f"キャッシュ期限切れ（差分更新せず全期間再取得）: {stock_code} ({age.days}日前)")
                self.misses += 1
                df = await fetch_func(start_date, end_date)
                if df is not None and not df.empty:
                    await self.set(stock_code, start_date, end_date, df)
                return df
        except Exception as e:
            logger.warning(f"日付解析エラー [{stock_code}]: {e}")

        existing_df = existing_df.copy()
        existing_df['Date'] = pd.to_datetime(existing_df['Date'])
        cache_latest_date = existing_df['Date'].max()
        cache_earliest_date = existing_df['Date'].min()

        # キャッシュの先頭が要求開始日をカバーしていない場合（例: 50日分しか
        # 溜まっていないキャッシュに対して200日分を要求した場合）は、差分では
        # 補えないため全期間を再取得する。末尾の新しさだけを見て「ヒット」と
        # 誤判定し、実際には足りないデータを返してしまうバグを防ぐ。
        if cache_earliest_date > start_dt:
            logger.debug(f"キャッシュの過去データ不足 [{stock_code}]: "
                        f"キャッシュ開始={cache_earliest_date.date()}, 要求開始={start_dt.date()} "
                        f"→ 全期間再取得")
            self.misses += 1
            df = await fetch_func(start_date, end_date)
            if df is not None and not df.empty:
                await self.set(stock_code, start_date, end_date, df)
                return df
            # 再取得に失敗した場合は、少なくとも既存キャッシュの範囲で返す
            filtered = existing_df[(existing_df['Date'] >= start_dt) & (existing_df['Date'] <= end_dt)].copy()
            return filtered if len(filtered) > 0 else None

        if cache_latest_date >= end_dt:
            # 既に十分新しい → API呼び出し不要
            self.hits += 1
            filtered = existing_df[(existing_df['Date'] >= start_dt) & (existing_df['Date'] <= end_dt)].copy()
            return filtered if len(filtered) > 0 else None

        # 差分取得: キャッシュ最新日の翌日 ～ end_date のみ問い合わせる
        delta_start_dt = cache_latest_date + timedelta(days=1)
        delta_start_str = delta_start_dt.strftime('%Y%m%d')

        logger.debug(f"差分取得 [{stock_code}]: {delta_start_str}~{end_date} "
                    f"（既存データは{cache_latest_date.date()}まで保有）")

        try:
            delta_df = await fetch_func(delta_start_str, end_date)
        except Exception as e:
            logger.warning(f"差分取得エラー [{stock_code}]: {e}")
            delta_df = None

        if delta_df is not None and not delta_df.empty:
            await self.set(stock_code, delta_start_str, end_date, delta_df)
            merged_result = self._load_cache_data(cache_path)
            if merged_result is not None:
                merged_df, _ = merged_result
                merged_df = merged_df.copy()
                merged_df['Date'] = pd.to_datetime(merged_df['Date'])
                self.hits += 1
                filtered = merged_df[(merged_df['Date'] >= start_dt) & (merged_df['Date'] <= end_dt)].copy()
                return filtered if len(filtered) > 0 else None

        # 差分取得が空（まだ新しい取引日のデータが無い等）→ 既存キャッシュの範囲で返す
        self.misses += 1
        filtered = existing_df[(existing_df['Date'] >= start_dt) & (existing_df['Date'] <= end_dt)].copy()
        return filtered if len(filtered) > 0 else None

    async def get(
        self,
        stock_code: str,
        start_date: str,
        end_date: str,
        max_age_days: int = 30
    ) -> Optional[pd.DataFrame]:
        """
        キャッシュからデータを取得（必要な期間のみ返す）
        
        Args:
            stock_code: 銘柄コード
            start_date: 開始日（YYYYMMDD）
            end_date: 終了日（YYYYMMDD）
            max_age_days: 最大有効日数（デフォルト30日）
        
        Returns:
            キャッシュされたDataFrame（指定期間のみ）、なければNone
        """
        cache_path = self._get_cache_path(stock_code)
        
        # デバッグログ: 取得開始
        logger.debug(f"🔍 キャッシュ取得開始: {stock_code}")
        logger.debug(f"  start_date: {start_date}, end_date: {end_date}")
        logger.debug(f"  キャッシュファイル存在: {cache_path.exists()}")
        
        result = self._load_cache_data(cache_path)
        
        if result is None:
            self.misses += 1
            logger.debug(f"  ❌ キャッシュファイルなし or 読み込み失敗")
            return None
        
        df, last_date = result
        
        # デバッグログ: キャッシュデータ情報
        logger.debug(f"  ✅ キャッシュデータ読み込み成功: {len(df)}行, 最終日: {last_date}")
        if 'Date' in df.columns and len(df) > 0:
            logger.debug(f"  Date範囲: {df['Date'].min()} ~ {df['Date'].max()}")
        
        # 最終更新日が古すぎる場合は無効
        try:
            last_update = datetime.strptime(last_date, '%Y%m%d')
            age = datetime.now() - last_update
            
            if age.days > max_age_days:
                logger.debug(f"キャッシュ期限切れ: {stock_code} (最終更新: {last_date}, {age.days}日前)")
                self.misses += 1
                return None
        except Exception as e:
            logger.warning(f"日付解析エラー [{stock_code}]: {e}")
            self.misses += 1
            return None
        
        # 必要な期間のデータを抽出
        try:
            if 'Date' in df.columns:
                df['Date'] = pd.to_datetime(df['Date'])
                start_dt = pd.to_datetime(start_date, format='%Y%m%d')
                end_dt = pd.to_datetime(end_date, format='%Y%m%d')
                
                # ★重要: キャッシュの最新日がend_dtと同日でない場合は無効
                # 1日許容にしていた際、「キャッシュは1日古くてもヒット」かつ
                # 「スクリーニング側も1日古くてOK」の両方が常に満たされてしまい、
                # 実質“真の当日データ”に一度も更新されないまま毎日1日遅れの
                # データを使い続けるという事故が起きたため、同日一致のみ許可に変更。
                # これによりキャッシュは「同日内の使い回し」専用となり、日が変われば
                # 必ず一度はAPIへ再取得を試みる（実際に古い場合はスクリーニング側の
                # 1日許容チェックが吸収する）。
                cache_latest_date = df['Date'].max()
                date_gap = (end_dt - cache_latest_date).days
                if date_gap > 0:
                    logger.debug(f"キャッシュデータが古い: {stock_code} "
                                f"(要求終了日: {end_dt.date()}, "
                                f"キャッシュ最新日: {cache_latest_date.date()}, "
                                f"差: {date_gap}日)")
                    self.misses += 1
                    return None
                
                filtered_df = df[(df['Date'] >= start_dt) & (df['Date'] <= end_dt)].copy()
                
                logger.debug(f"  第1フィルター: {len(filtered_df)}行 (start_dt <= Date <= end_dt)")
                
                if len(filtered_df) > 0:
                    self.hits += 1
                    logger.debug(f"  ✅ キャッシュヒット: {stock_code} ({len(filtered_df)}行)")
                    return filtered_df
                
                # end_dt が最新データより新しい場合（土日・祝日対策）
                # date_gap <= 5 が保証済みなので安全
                filtered_df = df[df['Date'] >= start_dt].copy()
                
                logger.debug(f"  第2フィルター: {len(filtered_df)}行 (Date >= start_dt)")
                
                if len(filtered_df) > 0:
                    self.hits += 1
                    logger.debug(f"  ✅ キャッシュヒット（部分）: {stock_code} ({len(filtered_df)}行)")
                    return filtered_df
                else:
                    logger.debug(f"  ❌ キャッシュに必要な期間のデータなし: {stock_code}")
                    self.misses += 1
                    return None
            else:
                self.misses += 1
                return None
        
        except Exception as e:
            logger.warning(f"データフィルタリングエラー [{stock_code}]: {e}")
            self.misses += 1
            return None
    
    async def bulk_update_from_snapshot(self, snapshot_df: pd.DataFrame) -> dict:
        """
        「1日分・全銘柄」のDataFrame（date-onlyの一括APIコールで取得したもの）を
        銘柄コードごとに分割し、それぞれの永続キャッシュファイルにマージする。

        毎日の差分更新で、銘柄ごとに370日分などの広い範囲を個別に再取得する
        代わりに、この1日分の一括データで全銘柄のキャッシュを一気に「当日分」
        まで前進させる。これによりAPIコール回数を銘柄数(3700+)から実質1回に
        減らせる。

        Args:
            snapshot_df: Code列を含む、1日分・全銘柄のDataFrame

        Returns:
            {'updated': 更新できた銘柄数, 'failed': 失敗した銘柄数}
        """
        if snapshot_df is None or len(snapshot_df) == 0:
            return {'updated': 0, 'failed': 0}

        if 'Code' not in snapshot_df.columns or 'Date' not in snapshot_df.columns:
            logger.warning("bulk_update_from_snapshot: Code/Date列が見つかりません")
            return {'updated': 0, 'failed': 0}

        updated = 0
        failed = 0
        date_str = pd.to_datetime(snapshot_df['Date'].iloc[0]).strftime('%Y%m%d')

        for code, group_df in snapshot_df.groupby('Code'):
            try:
                stock_code = str(code)
                ok = await self.set(stock_code, date_str, date_str, group_df.copy())
                if ok:
                    updated += 1
                else:
                    failed += 1
            except Exception as e:
                logger.debug(f"一括キャッシュ更新失敗 [{code}]: {e}")
                failed += 1

        logger.info(f"📦 一括キャッシュ更新完了: {updated}銘柄成功, {failed}銘柄失敗 (日付: {date_str})")
        return {'updated': updated, 'failed': failed}

    async def set(
        self,
        stock_code: str,
        start_date: str,
        end_date: str,
        df: pd.DataFrame
    ) -> bool:
        """
        データをキャッシュに保存（差分更新対応）
        
        既存のキャッシュがある場合は、新しいデータとマージします。
        
        Args:
            stock_code: 銘柄コード
            start_date: 開始日（YYYYMMDD）
            end_date: 終了日（YYYYMMDD）
            df: 保存するDataFrame
        
        Returns:
            成功したらTrue
        """
        if df is None or len(df) == 0:
            return False
        
        cache_path = self._get_cache_path(stock_code)
        
        # 既存のキャッシュを読み込む
        result = self._load_cache_data(cache_path)
        
        if result is not None:
            existing_df, _ = result
            
            # 既存データと新しいデータをマージ
            try:
                # Date列を datetime 型に変換
                existing_df['Date'] = pd.to_datetime(existing_df['Date'])
                df['Date'] = pd.to_datetime(df['Date'])
                
                # 重複を削除してマージ
                merged_df = pd.concat([existing_df, df]).drop_duplicates(subset=['Date'], keep='last')
                merged_df = merged_df.sort_values('Date').reset_index(drop=True)
                
                # 最終日付を取得
                last_date = merged_df['Date'].iloc[-1].strftime('%Y%m%d')
                
                logger.debug(f"キャッシュマージ: {stock_code} (既存: {len(existing_df)}行, 新規: {len(df)}行, 合計: {len(merged_df)}行)")
                
                return self._save_cache_data(cache_path, merged_df, last_date)
            
            except Exception as e:
                logger.warning(f"キャッシュマージエラー [{stock_code}]: {e}")
                # マージ失敗時は新しいデータで上書き
        
        # 新規保存
        try:
            df['Date'] = pd.to_datetime(df['Date'])
            last_date = df['Date'].iloc[-1].strftime('%Y%m%d')
            return self._save_cache_data(cache_path, df, last_date)
        
        except Exception as e:
            logger.warning(f"キャッシュ保存エラー [{stock_code}]: {e}")
            return False
    
    def get_stats(self) -> dict:
        """
        キャッシュ統計を取得
        
        Returns:
            統計情報の辞書
        """
        total_files = len(list(self.cache_dir.glob("*.pkl")))
        total_size_mb = sum(
            f.stat().st_size for f in self.cache_dir.glob("*.pkl")
        ) / (1024 * 1024)
        
        total_requests = self.hits + self.misses
        hit_rate = (self.hits / total_requests * 100) if total_requests > 0 else 0
        
        return {
            "files": total_files,
            "size_mb": round(total_size_mb, 2),
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round(hit_rate, 2)
        }
    
    def clear_old_cache(self, max_age_days: int = 30):
        """
        古いキャッシュファイルを削除
        
        Args:
            max_age_days: 削除する最大日数
        """
        now = datetime.now()
        deleted_count = 0
        
        for cache_file in self.cache_dir.glob("*.pkl"):
            # ファイルの最終更新日時をチェック
            mtime = datetime.fromtimestamp(cache_file.stat().st_mtime)
            age = now - mtime
            
            if age.days >= max_age_days:
                cache_file.unlink()
                deleted_count += 1
        
        if deleted_count > 0:
            logger.info(f"古いキャッシュを削除: {deleted_count}ファイル")
