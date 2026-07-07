import logging
import requests

log = logging.getLogger(__name__)

def search_songs(keyword, limit=10):
    try:
        url = "https://music.163.com/api/search/get"
        headers = {"User-Agent": "Mozilla/5.0"}
        data = {"s": keyword, "type": 1, "limit": limit, "offset": 0}
        resp = requests.post(url, headers=headers, data=data, timeout=10)
        result = resp.json()
        if result.get("code") == 200:
            songs = result.get("result", {}).get("songs", [])
            # 转换数据格式，适配项目需要
            formatted = []
            for s in songs:
                formatted.append({
                    "id": s.get("id"),
                    "name": s.get("name"),
                    "artist": ", ".join([a.get("name", "") for a in s.get("artists", [])]),
                    "album": s.get("album", {}).get("name", ""),
                    "duration": s.get("duration", 0)
                })
            return formatted
        return []
    except Exception as e:
        log.error("搜索歌曲失败: %s", e)
        return []

def get_audio_url(song_id):
    try:
        from pyncm.apis import track
        result = track.GetTrackAudio(song_id)
        if result and 'data' in result and len(result['data']) > 0:
            return result['data'][0].get('url', '')
        return ''
    except Exception as e:
        log.error("获取音频URL失败: %s", e)
        return ''

def get_song_detail(song_id):
    try:
        from pyncm.apis import track
        result = track.GetTrackDetail(song_id)
        if result and 'songs' in result and len(result['songs']) > 0:
            return result['songs'][0]
        return {}
    except Exception as e:
        log.error("获取歌曲详情失败: %s", e)
        return {}
