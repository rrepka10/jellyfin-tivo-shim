"""Jellyfin client for TiVo HME (runs under HME for Python, Python 3).

Settings come from jellyfin.ini, next to start.py:

    [jellyfin]
    url = https://jellyfin.example.com
    key = <API key>
    user = <Jellyfin user name>
    libraries = Movies, Shows

Jellyfin converts every video to MPEG-2, the only format this TiVo has played
properly. The TiVo fetches it through this server, which adds the API key.
"""
import http.client
import io
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from configparser import ConfigParser

import hme
from . import bars, remux

TITLE = 'Jellyfin'
CLASS_NAME = 'Jellyfin'

TICKS = 10000000  # Jellyfin counts time in 100 ns ticks
ROWS = 9
RATE = '29.97'  # the frame rate known to work on the TiVo
WATCHED = 0.92  # past this fraction, a video counts as watched
# Seconds each button skips. Presses add up, and the jump happens once they stop.
SKIPS = {hme.KEY_ADVANCE: 30, hme.KEY_REPLAY: -30,
         hme.KEY_FORWARD: 300, hme.KEY_REVERSE: -300}
REPORT_EVERY = 10  # seconds between reports to Jellyfin while playing
SAVE_EVERY = 60    # seconds between saves of the position while playing
# Notice within a minute if the TiVo loses power or its network: seconds of
# silence before checking on it, seconds between checks, and how many can fail.
KEEPALIVE = (30, 10, 3)
MIN_RESUME = 30  # seconds; stopping sooner than this saves nothing

WHITE, YELLOW, GREY, GREEN = 0xffffff, 0xffff00, 0x909090, 0x80ff80

PROFILE = {
    'Name': 'TiVo HME',
    'MaxStreamingBitrate': 8000000,
    'DirectPlayProfiles': [],
    # The TiVo gets a program stream, but Jellyfin's own ones make its sound cut
    # out. So ask for a transport stream, which remux.py repacks.
    'TranscodingProfiles': [
        {'Type': 'Video', 'Container': 'ts', 'VideoCodec': 'mpeg2video',
         'AudioCodec': 'ac3', 'Protocol': 'http', 'Context': 'Streaming',
         'MaxAudioChannels': '2'}],
    'CodecProfiles': [
        {'Type': 'Video', 'Codec': 'mpeg2video', 'Conditions': [
            {'Condition': 'LessThanEqual', 'Property': 'Width',
             'Value': '1280', 'IsRequired': True},
            {'Condition': 'LessThanEqual', 'Property': 'Height',
             'Value': '720', 'IsRequired': True}]}],
    # The TiVo can't draw subtitles, so Jellyfin draws them into the picture.
    'SubtitleProfiles': [
        {'Format': name, 'Method': 'Encode'} for name in
        ('srt', 'subrip', 'ass', 'ssa', 'vtt', 'webvtt', 'mov_text',
         'pgssub', 'dvdsub', 'dvbsub')],
}

NET_ERRORS = (urllib.error.URLError, http.client.HTTPException, socket.error,
              ValueError, KeyError, IndexError)

# Streams the TiVo may fetch: random token -> (Jellyfin path, query). Nothing
# else on the Jellyfin server can be reached through this one.
STREAMS = {}


def log(text):
    print(time.strftime('%H:%M:%S'), 'JELLYFIN', text, flush=True)


def clock(seconds):
    seconds = int(seconds)
    hours, minutes = seconds // 3600, seconds // 60 % 60
    if hours:
        return '%d:%02d:%02d' % (hours, minutes, seconds % 60)
    return '%d:%02d' % (minutes, seconds % 60)


#--- Jellyfin -----------------------------------------------------------

def picture_size(source):
    """The size to have Jellyfin make the picture. bars.py fills the rest of
    the screen with black."""
    for stream in source.get('MediaStreams', ()):
        if stream['Type'] == 'Video' and stream.get('Height'):
            ratio = None
            if stream.get('IsAnamorphic'):
                match = re.match(r'([\d.]+):([\d.]+)$',
                                 stream.get('AspectRatio') or '')
                if match and float(match.group(2)):
                    ratio = float(match.group(1)) / float(match.group(2))
            return bars.shape(stream['Width'], stream['Height'], ratio)
    return bars.WIDTH, bars.HEIGHT


class Server:
    def __init__(self):
        here = os.path.dirname(os.path.abspath(__file__))
        config = ConfigParser(strict=False, inline_comment_prefixes=(';',))
        config.read(os.path.join(os.path.dirname(here), 'jellyfin.ini'),
                    encoding='utf-8-sig')
        self.url = config.get('jellyfin', 'url').rstrip('/')
        self.key = config.get('jellyfin', 'key')
        self.libraries = [name.strip().lower() for name in
                          config.get('jellyfin', 'libraries').split(',')]
        name = config.get('jellyfin', 'user').lower()
        # An API key belongs to nobody, so the dashboard can't say who is
        # watching. Put the name where it shows the device instead.
        self.auth = ('MediaBrowser Client="TiVo", Device="TiVo (%s)", '
                     'DeviceId="%s", Version="1.0", Token="%s"' % (
                         re.sub(r'[^\w .-]', '', name, flags=re.ASCII),
                         uuid.uuid5(uuid.NAMESPACE_URL,
                                    'tivo-hme/%s' % uuid.getnode()).hex,
                         self.key))
        self.user = [user['Id'] for user in self.get('/Users')
                     if user['Name'].lower() == name][0]

    def open(self, path, query=None, method='GET', body=None, timeout=20):
        url = self.url + path
        if query:
            url += '?' + urllib.parse.urlencode(query)
        request = urllib.request.Request(url, method=method)
        request.add_header('Authorization', self.auth)
        if body is not None:
            request.data = json.dumps(body).encode('utf-8')
            request.add_header('Content-Type', 'application/json')
        return urllib.request.urlopen(request, timeout=timeout)

    def get(self, path, **query):
        return json.loads(self.open(path, query).read())

    def items(self, path, **query):
        query.setdefault('userId', self.user)
        return self.get(path, **query)['Items']

    def views(self):
        return [view for view in self.items('/UserViews')
                if view['Name'].lower() in self.libraries
                and view.get('CollectionType') in ('movies', 'tvshows')]

    def across_views(self, path, **query):
        """Ask library by library, so libraries left out of the settings
        never show up in the lists on the home screen."""
        found = []
        for view in self.views():
            found += self.items(path, parentId=view['Id'], limit=30, **query)
        return found

    def resumable(self):
        found = self.across_views('/UserItems/Resume', mediaTypes='Video')
        found.sort(key=lambda item: item['UserData'].get('LastPlayedDate')
                   or '', reverse=True)
        return found

    def next_up(self):
        return self.across_views('/Shows/NextUp', enableResumable='false')

    def titles(self, view):
        kind = (view['CollectionType'] == 'movies' and 'Movie') or 'Series'
        return self.items('/Items', parentId=view['Id'], recursive='true',
                          includeItemTypes=kind, sortBy='SortName',
                          enableImages='false')

    def search(self, text):
        found = []
        for view in self.views():
            kind = (view['CollectionType'] == 'movies' and 'Movie') or 'Series'
            found += self.items('/Items', parentId=view['Id'],
                                recursive='true', includeItemTypes=kind,
                                searchTerm=text, limit=60)
        # Jellyfin sorted each library. Put the best of all of them first.
        found.sort(key=lambda item: closeness(item['Name'], text))
        return found

    def seasons(self, series):
        return self.items('/Shows/%s/Seasons' % series['Id'])

    def episodes(self, season):
        return self.items('/Shows/%s/Episodes' % season['SeriesId'],
                          seasonId=season['Id'])

    def item(self, item_id):
        return self.get('/Items/' + item_id, userId=self.user)

    def poster(self, item_id, width, height):
        return self.open('/Items/%s/Images/Primary' % item_id,
                         {'maxWidth': width, 'maxHeight': height,
                          'format': 'Jpg', 'quality': 80}).read()

    def prepare(self, item, start):
        """Have Jellyfin choose how to convert an item for the TiVo. Returns
        a token for the stream, and what stop() needs to end it."""
        info = json.loads(self.open(
            '/Items/%s/PlaybackInfo' % item['Id'], {'userId': self.user},
            'POST', {'DeviceProfile': PROFILE, 'UserId': self.user,
                     'MaxStreamingBitrate': PROFILE['MaxStreamingBitrate'],
                     'EnableDirectPlay': False,
                     'EnableDirectStream': False}).read())
        source = info['MediaSources'][0]
        address = urllib.parse.urlsplit(source['TranscodingUrl'])
        query = dict((name, value) for name, value in
                     urllib.parse.parse_qsl(address.query)
                     if name.lower() not in ('apikey', 'api_key',
                                             'maxframerate', 'maxwidth',
                                             'maxheight'))
        query['Framerate'] = RATE
        query['AudioSampleRate'] = 48000
        query['Width'], query['Height'] = picture_size(source)
        query['StartTimeTicks'] = int(start * TICKS)
        if start and query.get('SubtitleMethod') == 'Encode':
            # Without this, Jellyfin 12.4 drops every video frame when it
            # draws text subtitles on a video that starts partway through.
            query['CopyTimestamps'] = 'true'
        token = uuid.uuid4().hex
        STREAMS[token] = (address.path, query)
        return token, {'deviceId': query['DeviceId'],
                       'playSessionId': info['PlaySessionId']}

    def stop(self, token, job):
        STREAMS.pop(token, None)
        self.open('/Videos/ActiveEncodings', job, 'DELETE').close()

    def save(self, item, position):
        """Remember in Jellyfin how far through a video we are."""
        length = item.get('RunTimeTicks', 0) // TICKS
        if length and position >= length * WATCHED:
            self.open('/UserPlayedItems/' + item['Id'],
                      {'userId': self.user}, 'POST').close()
            log('marked as watched: ' + item['Name'])
        elif position >= MIN_RESUME:
            self.save_position(item, position)
            log('saved %s for %s' % (clock(position), item['Name']))

    def save_position(self, item, position):
        self.open('/UserItems/%s/UserData' % item['Id'],
                  {'userId': self.user}, 'POST',
                  {'PlaybackPositionTicks': int(position * TICKS)}).close()

    def report(self, event, item, job, position, paused=False):
        """Tell Jellyfin what is playing, for its dashboard. event is '',
        '/Progress' or '/Stopped'."""
        self.open('/Sessions/Playing' + event, None, 'POST', {
            'ItemId': item['Id'], 'PlaySessionId': job['playSessionId'],
            'PositionTicks': int(position * TICKS), 'IsPaused': paused,
            'CanSeek': False, 'PlayMethod': 'Transcode'}, timeout=10).close()


class Reporter(threading.Thread):
    """Reports one playback to Jellyfin until finish(). It has its own thread
    so that a slow server never holds up the remote control."""
    def __init__(self, app):
        threading.Thread.__init__(self)
        self.daemon = True
        self.app = app
        self.item = app.item
        self.job = app.job
        self.lock = threading.Lock()
        self.done = threading.Event()

    def attempt(self, action, *args):
        try:
            action(*args)
        except NET_ERRORS as msg:
            log('report failed: %r' % (msg,))

    def run(self):
        event = ''
        saved = time.time()
        while True:
            with self.lock:
                if self.done.is_set():
                    return
                since = self.app.timing[1]
                paused = self.app.started and since is None
                position = self.app.position()
                self.attempt(server().report, event, self.item, self.job,
                             position, paused)
                length = self.item.get('RunTimeTicks', 0) // TICKS
                if since and time.time() - saved >= SAVE_EVERY:
                    saved = time.time()
                    if position >= MIN_RESUME and not (
                            length and position >= length * WATCHED):
                        self.attempt(server().save_position, self.item,
                                     position)
            event = '/Progress'
            self.done.wait(REPORT_EVERY)

    def finish(self, position):
        # Taking the lock means no late report can follow this one.
        self.done.set()
        with self.lock:
            self.attempt(server().report, '/Stopped', self.item, self.job,
                         position)


_server = None


def server():
    global _server
    if _server is None:
        _server = Server()
    return _server


def serve(handler, path, body):
    """Called by start.py for requests under /jellyfin/. Passes a prepared
    stream from Jellyfin through to the TiVo."""
    match = re.match(r'/jellyfin/play/([0-9a-f]{32})\.mpg$', path)
    if not match:
        return False
    if match.group(1) not in STREAMS:
        handler.send_error(404)
        return True
    if not body:
        handler._ok('video/mpeg')
        return True
    address, query = STREAMS[match.group(1)]
    try:
        # Jellyfin may have to extract subtitles first, which can be slow.
        source = server().open(address, query, timeout=60)
    except NET_ERRORS as msg:
        log('Jellyfin refused the stream: %r' % (msg,))
        handler.send_error(502)
        return True
    total = 0
    remuxer = remux.Remuxer()
    try:
        handler._ok('video/mpeg')
        while True:
            block = source.read(handler.BUFSIZE)
            if block:
                packed = remuxer.feed(block)
            else:
                packed = remuxer.finish()
            handler.wfile.write(packed)
            total += len(packed)
            if not block:
                break
        log('stream finished, %d MB' % (total >> 20))
        if remuxer.bars.problem:
            log('no black bars: ' + remuxer.bars.problem)
    except (socket.error, http.client.HTTPException) as msg:
        log('stream closed after %d MB: %s' % (total >> 20, msg))
        # Give the handler nothing left to send down a dead connection.
        try:
            handler.wfile.close()
        except OSError:
            pass
        handler.wfile = io.BytesIO()
    source.close()
    return True


#--- Menus --------------------------------------------------------------

class Row:
    """One menu line. choose() runs when it is selected; item, if there is
    one, supplies the poster and details."""
    def __init__(self, label, choose, item=None, color=WHITE):
        self.label = label
        self.choose = choose
        self.item = item
        self.color = color


class Menu:
    def __init__(self, title, rows, text=''):
        self.title = title
        self.rows = rows
        self.text = text
        self.selected = 0


class Search(Menu):
    """A menu of results, with letters to pick beside it."""
    KEYS = list('ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789') + ['Space', 'Delete']
    COLUMNS = 6
    # The number keys type like a phone's: press again for the next letter.
    PHONE = {hme.KEY_NUM0: ' 0', hme.KEY_NUM1: '1', hme.KEY_NUM2: 'ABC2',
             hme.KEY_NUM3: 'DEF3', hme.KEY_NUM4: 'GHI4',
             hme.KEY_NUM5: 'JKL5', hme.KEY_NUM6: 'MNO6',
             hme.KEY_NUM7: 'PQRS7', hme.KEY_NUM8: 'TUV8',
             hme.KEY_NUM9: 'WXYZ9'}
    SAME_KEY = 1.2      # seconds in which a second press changes the letter

    def __init__(self):
        Menu.__init__(self, 'Search', [])
        self.query = ''
        self.found = ''        # what the results are for
        self.typing = True      # or else choosing a result
        self.key = 0
        self.last = (None, 0)

    def add(self, letter):
        # No leading or double spaces
        if letter != ' ' or self.query[-1:].strip():
            self.query += letter
        self.last = (None, 0)

    def delete(self):
        self.query = self.query[:-1]
        self.last = (None, 0)

    def phone(self, keynum):
        letters = self.PHONE[keynum]
        if not self.query.strip():
            letters = letters.strip()
        last, when = self.last
        now = time.time()
        if keynum == last and now - when < self.SAME_KEY and (
                self.query[-1:] in letters and self.query):
            letter = letters[(letters.index(self.query[-1]) + 1) %
                             len(letters)]
            self.query = self.query[:-1]
        else:
            letter = letters[0]
        self.add(letter)
        self.last = (keynum, now)

    def step(self, keynum):
        """Move among the letters. Returns False when going off the left."""
        row, column = divmod(self.key, self.COLUMNS)
        rows = (len(self.KEYS) + self.COLUMNS - 1) // self.COLUMNS
        wide = row == rows - 1      # Space and Delete take three columns each
        if keynum == hme.KEY_LEFT:
            if column == 0:
                return False
            column -= 1
        elif keynum == hme.KEY_RIGHT:
            column = min(column + 1, wide and 1 or self.COLUMNS - 1)
        else:
            row = (row + (keynum == hme.KEY_DOWN and 1 or -1)) % rows
            if wide:
                column *= 3
            if row == rows - 1:
                column //= 3
        self.key = row * self.COLUMNS + column
        return True


def closeness(name, text):
    name = name.lower()
    text = text.lower()
    if name.startswith('the ') and not text.startswith('the'):
        name = name[4:]
    if name.startswith(text):
        return 0
    return (' ' + text in name and 1) or 2


def name_of(item, full=False):
    name = item['Name']
    if item['Type'] == 'Episode':
        number = item.get('IndexNumber')
        if full:
            where = ''
            if number is not None and item.get('ParentIndexNumber') is not None:
                where = 'S%d E%d ' % (item['ParentIndexNumber'], number)
            return '%s: %s%s' % (item.get('SeriesName', ''), where, name)
        if number is not None:
            return '%d. %s' % (number, name)
    elif item['Type'] == 'Movie' and item.get('ProductionYear'):
        return '%s (%d)' % (name, item['ProductionYear'])
    return name


def position_of(item):
    return item.get('UserData', {}).get('PlaybackPositionTicks', 0) // TICKS


class Jellyfin(hme.Application):
    def startup(self):
        self.menus = []
        self.ui = None
        self.stream = None
        self.bar = None
        self.ticket = 0
        connection = self.context.connection
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in zip(('TCP_KEEPIDLE', 'TCP_KEEPINTVL',
                                'TCP_KEEPCNT'), KEEPALIVE):
            if hasattr(socket, name):
                connection.setsockopt(socket.IPPROTO_TCP,
                                      getattr(socket, name), value)

    def mainloop(self):
        # However this ends, stop the conversion and save the position.
        try:
            hme.Application.mainloop(self)
        except socket.error as msg:
            log('lost the TiVo: %s' % msg)
        finally:
            self.cleanup()

    def handle_resolution(self):
        for resolution in self.resolutions:
            if resolution[:2] == (1280, 720):
                return resolution
        return self.current_resolution

    def set_resolution(self, resolution):
        # The TiVo announces this at the start, sometimes more than once.
        hme.Application.set_resolution(self, resolution)
        if not self.ui:
            self.build()
            self.home()

    def handle_idle(self, idle):
        return True

    # Screen layout, for 1280x720

    def build(self):
        self.root.set_bounds(0, 0, 1280, 720)
        self.ui = self.root.child(0, 0, 1280, 720, colornum=0x101820)
        self.big = hme.Font(self, size=40, style=hme.FONT_BOLD)
        self.font = hme.Font(self, size=30)
        self.small = hme.Font(self, size=22)
        self.title = self.ui.child(64, 44, 1152, 54)
        self.lines = [self.ui.child(64, 116 + i * 50, 760, 46)
                      for i in range(ROWS)]
        self.poster = self.ui.child(860, 116, 356, 380)
        self.about = self.ui.child(860, 508, 356, 150)
        self.text = self.ui.child(64, 290, 760, 280)
        self.status = self.ui.child(64, 590, 760, 60)
        # The letters for searching, where the poster goes in other menus
        self.keys = self.ui.child(860, 116, 372, 380, visible=False)
        self.letters = []
        for i, key in enumerate(Search.KEYS):
            row, column = divmod(i, Search.COLUMNS)
            wide = (len(key) > 1 and 3) or 1
            self.letters.append(self.keys.child(
                column * wide * 62, row * 54, wide * 62 - 6, 48))
        self.lit = None

    def write(self, view, text, font=None, color=WHITE, flags=0):
        view.set_text(text or ' ', font=font or self.font, colornum=color,
                      flags=flags | hme.RSRC_HALIGN_LEFT)

    def say(self, text):
        self.write(self.status, text, self.small, GREEN)

    def draw(self):
        menu = self.menus[-1]
        searching = isinstance(menu, Search)
        self.keys.set_visible(searching)
        self.poster.set_visible(not searching)
        if searching:
            self.draw_letters(menu)
        self.write(self.title, menu.title, self.big)
        top = menu.selected // ROWS * ROWS
        page = menu.rows[top:top + ROWS]
        for i, line in enumerate(self.lines):
            if i < len(page):
                chosen = top + i == menu.selected and not (
                    searching and menu.typing)
                self.write(line, (chosen and '> ' or '   ') + page[i].label,
                           color=(chosen and YELLOW) or page[i].color)
            else:
                self.write(line, '')
        self.write(self.text, menu.text, self.small,
                   flags=hme.RSRC_TEXT_WRAP | hme.RSRC_VALIGN_TOP)
        if searching:
            self.say(self.search_status(menu))
        elif len(menu.rows) > ROWS:
            self.say('%d of %d.  CHAN UP/DOWN moves a page.' %
                     (menu.selected + 1, len(menu.rows)))
        else:
            self.say((not menu.rows and 'Nothing here.') or '')
        # Load the poster once the highlight has stopped moving.
        self.ticket += 1
        self.send_key(hme.KEY_TIVO, self.ticket,
                      animtime=(searching and 0.6) or 0.3)

    def draw_letters(self, menu):
        menu.title = 'Search: ' + menu.query + ((menu.typing and '_') or '')
        lit = -1
        if menu.typing:
            lit = menu.key
        for i, key in enumerate(Search.KEYS):
            # Only redraw what changed. The first time, that is everything.
            if self.lit is None or i in (lit, self.lit):
                self.letters[i].set_text(
                    key, font=self.font,
                    colornum=(i == lit and YELLOW) or GREY)
        self.lit = lit

    def search_status(self, menu):
        if not menu.query.strip():
            return ('Pick letters, or type with the number keys.  '
                    'LEFT goes back.')
        if menu.query.strip() != menu.found:
            return 'Searching...'
        if not menu.rows:
            return 'Nothing found.'
        if menu.typing:
            return '%d found.  Press PLAY to choose one.' % (
                len(menu.rows))
        return '%d of %d.  RIGHT goes back to the letters.' % (
            menu.selected + 1, len(menu.rows))

    def find(self, menu):
        """Search, once the typing has paused."""
        query = menu.query.strip()
        if query == menu.found:
            return
        try:
            found = query and server().search(query) or []
        except NET_ERRORS as msg:
            log('error: %r' % (msg,))
            self.say("Can't reach Jellyfin. Try again.")
            return
        menu.rows = self.rows(found)
        for row in menu.rows:
            if row.item['Type'] == 'Series':
                row.label += '  (show)'
        menu.selected = 0
        menu.found = query
        self.draw()

    def search_key(self, menu, keynum, rawcode):
        if keynum in Search.PHONE:
            menu.typing = True
            menu.phone(keynum)
        elif keynum == hme.KEY_UNKNOWN and rawcode:
            letter = hme.qwerty_map(rawcode)
            if letter == '?':
                return
            menu.typing = True
            menu.add(letter)
        elif keynum == hme.KEY_CLEAR and menu.query:
            menu.typing = True
            menu.delete()
        elif not menu.typing:
            if keynum == hme.KEY_RIGHT:
                menu.typing = True
            else:
                return self.menu_key(keynum)
        elif keynum == hme.KEY_SELECT:
            key = Search.KEYS[menu.key]
            if key == 'Delete':
                menu.delete()
            else:
                menu.add((key == 'Space' and ' ') or key)
        elif keynum in (hme.KEY_LEFT, hme.KEY_RIGHT, hme.KEY_UP,
                        hme.KEY_DOWN):
            if not menu.step(keynum):
                if not menu.rows:
                    return self.menu_key(keynum)
                menu.typing = False
        elif keynum in (hme.KEY_ENTER, hme.KEY_PLAY) and menu.rows:
            menu.typing = False
        else:
            return
        self.draw()

    def draw_details(self):
        menu = self.menus[-1]
        if isinstance(menu, Search):
            self.write(self.about, '')
            return self.find(menu)
        item = menu.rows and menu.rows[menu.selected].item
        self.poster.clear_resource()
        if not item:
            self.write(self.about, '')
            return
        facts = []
        if item.get('RunTimeTicks'):
            facts.append(clock(item['RunTimeTicks'] // TICKS))
        if position_of(item):
            facts.append('stopped at ' + clock(position_of(item)))
        if item.get('UserData', {}).get('Played'):
            facts.append('watched')
        self.write(self.about, ', '.join(facts), self.small, GREY,
                   hme.RSRC_TEXT_WRAP | hme.RSRC_VALIGN_TOP)
        for item_id in (item['Id'], item.get('SeriesId')):
            if item_id:
                try:
                    data = server().poster(item_id, 356, 380)
                except NET_ERRORS:
                    continue
                self.poster.set_image(data=data, flags=hme.RSRC_VALIGN_TOP)
                return

    # Menus

    def push(self, make):
        """Open the menu that make() returns, or say why it can't."""
        try:
            menu = make()
        except NET_ERRORS as msg:
            log('error: %r' % (msg,))
            self.say("Can't reach Jellyfin. Try again.")
            return
        self.menus.append(menu)
        self.draw()

    def home(self):
        def make():
            jf = server()
            rows = [Row('Search', lambda: self.push(Search)),
                    Row('Continue watching', lambda: self.push(lambda: Menu(
                        'Continue watching',
                        self.rows(jf.resumable(), full=True)))),
                    Row('Next up', lambda: self.push(lambda: Menu(
                        'Next up', self.rows(jf.next_up(), full=True))))]
            for view in jf.views():
                rows.append(Row(view['Name'], lambda view=view: self.push(
                    lambda: Menu(view['Name'], self.rows(jf.titles(view)))),
                    view))
            return Menu('Jellyfin', rows)
        self.write(self.title, 'Jellyfin', self.big)
        self.say('Loading...')
        self.wfile.flush()
        self.push(make)

    def rows(self, items, full=False):
        rows = []
        for item in items:
            label, color = name_of(item, full), WHITE
            if item.get('UserData', {}).get('Played'):
                color = GREY
            rows.append(Row(label, lambda item=item: self.choose(item), item,
                            color))
        return rows

    def choose(self, item):
        jf = server()
        if item['Type'] == 'Series':
            self.push(lambda: Menu(item['Name'], self.rows(jf.seasons(item))))
        elif item['Type'] == 'Season':
            self.push(lambda: Menu(
                '%s: %s' % (item.get('SeriesName', ''), item['Name']),
                self.rows(jf.episodes(item))))
        else:
            self.push(lambda: self.play_menu(item))

    def play_menu(self, item):
        item = server().item(item['Id'])
        rows = []
        position = position_of(item)
        if position:
            rows.append(Row('Resume at ' + clock(position),
                            lambda: self.play(item, position), item))
        rows.append(Row('Play from the beginning',
                        lambda: self.play(item, 0), item))
        return Menu(name_of(item, full=True), rows,
                    item.get('Overview') or '')

    # Playing

    def play(self, item, start):
        self.say('Loading. This takes about 15 seconds...')
        self.wfile.flush()
        if not self.start_stream(item, start):
            self.say("Jellyfin can't play this one.")

    def start_stream(self, item, start):
        try:
            self.token, self.job = server().prepare(item, start)
        except NET_ERRORS as msg:
            log('error: %r' % (msg,))
            return False
        log('playing %s from %s' % (name_of(item, True), clock(start)))
        self.item = item
        self.target = None      # where a skip in progress is heading
        # Seconds played up to the last pause, and when playing resumed. One
        # value, so that the Reporter never sees half of a change.
        self.timing = (start, None)
        self.started = False    # until the TiVo shows a picture
        self.reporter = Reporter(self)
        self.reporter.start()
        host = self.context.headers.get('Host')
        if not host:
            host = '%s:%d' % self.context.connection.getsockname()[:2]
        self.stream = hme.Stream(
            self, 'http://%s/jellyfin/play/%s.mpg' % (host, self.token),
            'video/mpeg')
        return True

    def skip(self, seconds):
        if self.target is None:
            self.target = self.position()
        self.target = max(self.target + seconds, 0)
        if self.item.get('RunTimeTicks'):
            self.target = min(self.target,
                              max(self.item['RunTimeTicks'] // TICKS - 10, 0))
        self.show_bar(True, 'Skip to ' + clock(self.target))
        self.ticket += 1
        self.send_key(hme.KEY_TIVO, self.ticket, animtime=1.5)

    def jump(self):
        """A live stream can't be searched, so start another one from the
        new position."""
        target = self.target
        self.show_bar(True, 'Loading ' + clock(target))
        self.close_stream()
        self.end_session()
        if not self.start_stream(self.item, target):
            self.back_to_menu("Jellyfin couldn't skip to there.")

    def position(self):
        """The TiVo reports no position for these streams, so keep time."""
        played, since = self.timing
        if since is not None:
            played += time.time() - since
        return played

    def set_playing(self, playing):
        if not playing:
            self.timing = (self.position(), None)
        elif self.timing[1] is None:
            self.timing = (self.timing[0], time.time())

    def end_session(self):
        """Save the position and end the conversion. Sends the TiVo nothing,
        so it is safe after the TiVo has gone."""
        self.set_playing(False)
        position = self.position()
        actions = [lambda: self.reporter.finish(position),
                   lambda: server().stop(self.token, self.job)]
        if self.started:
            actions.append(lambda: server().save(self.item, position))
        for action in actions:
            try:
                action()
            except NET_ERRORS as msg:
                log('error: %r' % (msg,))

    def close_stream(self):
        self.root.clear_resource()
        self.stream.close()
        self.stream = None
        self.wfile.flush()

    def stop(self, message=''):
        self.close_stream()
        self.end_session()
        self.back_to_menu(message)

    def back_to_menu(self, message):
        self.show_bar(False)
        self.ui.set_visible(True)
        # Show the play menu again, with the new resume point.
        self.menus.pop()
        self.push(lambda: self.play_menu(self.item))
        if message:
            self.say(message)

    def show_bar(self, show, text=None):
        if self.bar:
            self.bar.remove()
            self.bar = None
        if show:
            text = text or clock(self.position())
            if self.item.get('RunTimeTicks'):
                text += ' / ' + clock(self.item['RunTimeTicks'] // TICKS)
            self.bar = self.root.child(64, 590, 1152, 70, colornum=0x101820)
            self.write(self.bar.child(20, 10, 1112, 50),
                       '%s     %s' % (text, name_of(self.item, True)))

    def handle_resource_info(self, resource, status, info):
        if self.stream is None or resource != self.stream.id:
            return
        if status == hme.RSRC_STATUS_READY:
            self.root.set_resource(self.stream)
            self.ui.set_visible(False)
            if self.target is None:
                self.show_bar(False)
        elif status == hme.RSRC_STATUS_PLAYING:
            self.started = True
            self.set_playing(True)
        elif status in (hme.RSRC_STATUS_PAUSED, hme.RSRC_STATUS_EOB):
            self.set_playing(False)
        elif status == hme.RSRC_STATUS_ERROR:
            log('TiVo error %s' % info)
            self.stop("The TiVo couldn't play this.")
        elif status in (hme.RSRC_STATUS_END, hme.RSRC_STATUS_CLOSED):
            log('ended at %s' % clock(self.position()))
            self.stop()

    def cleanup(self):
        if self.stream is not None:
            self.stream = None
            self.end_session()

    # Remote control

    def handle_key_press(self, keynum, rawcode=None):
        if keynum == hme.KEY_TIVO:
            if rawcode != self.ticket:
                pass
            elif self.stream is None:
                if self.menus:
                    self.draw_details()
            elif self.target is not None:
                self.jump()
        elif self.stream is not None:
            self.playing_key(keynum)
        elif self.menus and isinstance(self.menus[-1], Search):
            self.search_key(self.menus[-1], keynum, rawcode)
        elif self.menus:
            self.menu_key(keynum)
        elif keynum == hme.KEY_LEFT:
            self.active = False
        else:
            self.home()

    def handle_key_repeat(self, keynum, rawcode=None):
        if keynum in (hme.KEY_UP, hme.KEY_DOWN, hme.KEY_CHANNELUP,
                      hme.KEY_CHANNELDOWN) or keynum in SKIPS:
            self.handle_key_press(keynum, rawcode)

    def playing_key(self, keynum):
        if keynum in SKIPS:
            self.skip(SKIPS[keynum])
        elif self.target is not None:
            if keynum in (hme.KEY_SELECT, hme.KEY_PLAY):
                self.jump()
            elif keynum in (hme.KEY_LEFT, hme.KEY_CLEAR):
                self.target = None
                self.show_bar(False)
        elif keynum in (hme.KEY_LEFT, hme.KEY_CLEAR, hme.KEY_OPT_STOP):
            self.stop()
        elif keynum == hme.KEY_PAUSE and self.stream.speed:
            self.stream.pause()
            self.set_playing(False)
            self.show_bar(True)
        elif keynum in (hme.KEY_PAUSE, hme.KEY_PLAY):
            self.stream.play()
            self.show_bar(False)
        elif keynum == hme.KEY_INFO:
            self.show_bar(not self.bar)

    def menu_key(self, keynum):
        menu = self.menus[-1]
        step = {hme.KEY_UP: -1, hme.KEY_DOWN: 1, hme.KEY_CHANNELUP: -ROWS,
                hme.KEY_CHANNELDOWN: ROWS}.get(keynum)
        if step and menu.rows:
            last = len(menu.rows) - 1
            if abs(step) == 1:
                menu.selected = (menu.selected + step) % len(menu.rows)
            else:
                menu.selected = min(max(menu.selected + step, 0), last)
            self.draw()
        elif keynum in (hme.KEY_SELECT, hme.KEY_RIGHT, hme.KEY_PLAY):
            if menu.rows:
                menu.rows[menu.selected].choose()
        elif keynum == hme.KEY_LEFT:
            if len(self.menus) > 1:
                self.menus.pop()
                self.draw()
            else:
                self.active = False
