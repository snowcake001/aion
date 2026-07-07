import logging
import time
from pyncm import apis

log = logging.getLogger(__name__)

__initiated = False
__last_login_time = 0
__SESSION_TTL = 3600

# 在这里填写你的网易云账号
NETEASE_PHONE = "18962547050"
NETEASE_PASSWORD = "wxl19961108W"

def ensure_login():
    global __initiated, __last_login_time
    now = time.time()
    if __initiated and (now - __last_login_time < __SESSION_TTL):
        return
    try:
        apis.login.LoginViaCellphone(NETEASE_PHONE, NETEASE_PASSWORD)
        __initiated = True
        __last_login_time = now
        log.info("pyncm 手机号登录成功")
    except Exception as e:
        log.error("pyncm 登录失败: %s", e)

def search_songs(keyword, limit=10):
    ensure_login()
    try:
        result = apis.track.SearchTracks(keyword, limit=limit)
        if result and 'songs' in result:
            return result['songs']
        return []
    except Exception as e:
        log.error("搜索歌曲失败: %s", e)
        return []

def get_audio_url(song_id):
    ensure_login()
    try:
        result = apis.track.GetTrackAudio(song_id)
        if result and 'data' in result and len(result['data']) > 0:
            return result['data'][0].get('url', '')
        return ''
    except Exception as e:
        log.error("获取音频URL失败: %s", e)
        return ''
def get_song_detail(song_id):
    ensure_login()
    try:
        result = apis.track.GetTrackDetail(song_id)
        if result and 'songs' in result and len(result['songs']) > 0:
            return result['songs'][0]
        return {}
    except Exception as e:
        log.error("获取歌曲详情失败: %s", e)
        return {}