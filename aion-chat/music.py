import logging
from pyncm import apis

log = logging.getLogger(__name__)

def search_songs(keyword, limit=10):
    try:
        result = apis.cloudsearch.GetSearchResult(
            keyword=keyword,
            stype=1,
            limit=limit,
            offset=0
        )
        if result and result.get('result', {}).get('songs'):
            songs = result['result']['songs']
            for s in songs:
                s['artist'] = '/'.join([a.get('name', '') for a in s.get('ar', [])])
            return songs
        return []
    except Exception as e:
        log.error(f'搜索失败: {e}')
        return []

def get_audio_url(song_id):
    try:
        result = apis.track.GetTrackAudio(song_id)
        if result and result.get('data') and len(result['data']) > 0:
            return result['data'][0].get('url', '')
        return ''
    except Exception as e:
        log.error(f'获取音频失败: {e}')
        return ''

def get_song_detail(song_id):
    try:
        result = apis.track.GetTrackDetail(song_id)
        if result and result.get('songs') and len(result['songs']) > 0:
            return result['songs'][0]
        return {}
    except Exception as e:
        log.error(f'获取详情失败: {e}')
        return {}


def reload_login():
    """使用 MUSIC_U Cookie 登录网易云，获得 VIP 播放权限"""
    try:
        from config import SETTINGS
        music_u = SETTINGS.get("netease_music_u", "")
        session = apis.GetCurrentSession()
        if music_u:
            session.cookies.set("MUSIC_U", music_u, domain=".music.163.com")
            status = apis.login.GetCurrentLoginStatus()
            log.info(f"网易云登录状态: {status}")
        else:
            session.cookies.clear()
            log.info("MUSIC_U 为空，已清除登录态")
    except Exception as e:
        log.error(f"网易云登录失败: {e}")
