import 'dart:async';

import 'package:auto_edit_client/auto_edit_client.dart';
import 'package:flutter/material.dart';

import '../format.dart';
import '../theme.dart';
import '../widgets.dart';

const trialLabel = {'manual': 'Reel de teste (você promove)', 'auto': 'Reel de teste (promove sozinho)'};

/// Publicar no Instagram — next to the YouTube card on Resultado. A Reel, or a
/// trial reel (only non-followers see it; promoted by hand in the Instagram
/// app or by Instagram if it does well), with progress over SSE.
class InstagramCard extends StatefulWidget {
  const InstagramCard({super.key, required this.client, required this.id, required this.onSettings});

  final AutoEditClient client;
  final String id;
  final VoidCallback onSettings;

  @override
  State<InstagramCard> createState() => InstagramCardState();
}

class InstagramCardState extends State<InstagramCard> {
  PublishState? _d;
  String? _error;
  bool _again = false;
  bool _filled = false;
  bool _sending = false;
  int? _pct;
  String? _step;
  StreamSubscription<JobEvent>? _stream;

  final _caption = TextEditingController();
  String _trial = 'off';
  bool _feed = true;

  AutoEditApi get _api => widget.client.api;

  @override
  void initState() {
    super.initState();
    _caption.addListener(() => setState(() {}));
    unawaited(_load());
  }

  @override
  void dispose() {
    unawaited(_stream?.cancel());
    _caption.dispose();
    super.dispose();
  }

  Future<void> _load() async {
    final PublishState d;
    try {
      d = await _api.getPublish(widget.id);
    } catch (_) {
      if (mounted) setState(() => _d = null);
      return;
    }
    if (!mounted) return;
    setState(() => _d = d);
    if (d.instagram?.job?.status == 'running') _openStream();
  }

  void _openStream() {
    if (_stream != null) return;
    _pct ??= 0;
    _stream = _api
        .videoEvents(widget.id)
        .listen(
          (ev) {
            switch (ev.type) {
              case 'progress':
                setState(() => _pct = ev.pct);
              case 'log':
                setState(() => _step = ev.line);
              case 'done':
                _closeStream();
                _again = false;
                unawaited(_load());
              case 'error':
                _closeStream();
                setState(
                  () => _error = (ev.message ?? 'a publicação falhou').replaceFirst(RegExp('^PublishError: '), ''),
                );
                unawaited(_load());
            }
          },
          onError: (Object _) {
            _closeStream();
            unawaited(_load());
          },
          cancelOnError: true,
        );
  }

  void _closeStream() {
    unawaited(_stream?.cancel());
    _stream = null;
    if (mounted) {
      setState(() {
        _pct = null;
        _step = null;
      });
    }
  }

  Future<void> _publish() async {
    final ig = _d!.instagram!;
    setState(() {
      _error = null;
      _sending = true;
    });
    try {
      await _api.publishInstagram(
        widget.id,
        InstagramPublishRequest(
          caption: _caption.text.trim(),
          trial: _trial,
          shareToFeed: _trial == 'off' && _feed,
          force: ig.published.isNotEmpty,
        ),
      );
      setState(() => _pct = 0);
      _openStream();
    } catch (e) {
      setState(() => _error = errorText(e));
    } finally {
      if (mounted) setState(() => _sending = false);
    }
  }

  Future<void> _open(String url) async {
    try {
      await _api.openUrl(OpenUrlRequest(url: url));
    } catch (e) {
      setState(() => _error = errorText(e));
    }
  }

  @override
  Widget build(BuildContext context) {
    final d = _d;
    final ig = d?.instagram;
    if (d == null || !d.eligible || ig == null) return const SizedBox.shrink();
    final a = ig.account;
    final running = _pct != null;
    final showForm = a.connected && ig.problem == null && !running && (ig.published.isEmpty || _again);
    if (showForm && !_filled) {
      _caption.text = ig.defaults.caption ?? '';
      _trial = 'off';
      _feed = ig.defaults.shareToFeed ?? true;
      _filled = true;
    }
    final maxLen = ig.limits.caption ?? 2200;
    final maxTags = ig.limits.hashtags ?? 30;
    final tags = '#'.allMatches(_caption.text).length;
    final over = _caption.text.length > maxLen || tags > maxTags;
    final notes = [
      if (_trial != 'off') 'O Reel de teste não aparece no seu perfil nem pros seguidores até ser promovido.',
      if (a.method != 'facebook' || _trial != 'off')
        a.cloudflared
            ? 'O Instagram baixa o vídeo de um link temporário que fecha assim que ele termina.'
            : 'O Instagram baixa o vídeo de um link temporário (na primeira vez, o Auto-Edit baixa o cloudflared, ~30 MB).',
      if (d.type != VideoType.short && d.thumbnail) 'A thumbnail escolhida vai como capa.',
    ];
    return Panel(
      title: 'Publicar no Instagram',
      subtitle: Text(
        a.connected
            ? 'Conectado como @${a.username ?? '?'}'
            : a.needsReconnect
            ? 'O token venceu: conecte de novo em Configurações'
            : 'Instagram não conectado',
      ),
      children: [
        if (_error != null) Notice(_error!),
        if (ig.problem != null) Notice(ig.problem!, tone: Tone.warn),
        for (final p in ig.published.reversed) _Posted(p: p, onOpen: _open),
        if (!a.connected) ...[
          const Text.rich(
            TextSpan(
              style: TextStyle(fontSize: 12.5, color: Tokens.faint, height: 1.5),
              children: [
                TextSpan(text: 'O Instagram ainda não está conectado neste computador. O passo a passo está em '),
                TextSpan(
                  text: 'Configurações → Instagram',
                  style: TextStyle(fontWeight: FontWeight.w600, color: Tokens.text),
                ),
                TextSpan(text: ' (é uma vez só).'),
              ],
            ),
          ),
          const SizedBox(height: 10),
          Align(
            alignment: Alignment.centerLeft,
            child: FilledButton(onPressed: widget.onSettings, child: const Text('Abrir Configurações')),
          ),
        ],
        if (running) _IgProgress(pct: _pct!, step: _step),
        if (a.connected && !running && ig.published.isNotEmpty && !_again && ig.problem == null)
          Align(
            alignment: Alignment.centerLeft,
            child: TextButton(
              onPressed: () => setState(() {
                _again = true;
                _filled = false;
              }),
              child: const Text('Publicar de novo'),
            ),
          ),
        if (showForm) ...[
          Text.rich(
            TextSpan(
              text: 'Legenda  ',
              style: const TextStyle(fontSize: 13, color: Tokens.dim),
              children: [
                TextSpan(
                  text: '${_caption.text.length}/$maxLen${tags > 0 ? ' · $tags/$maxTags hashtags' : ''}',
                  style: TextStyle(fontFamily: Tokens.mono, fontSize: 12, color: over ? Tokens.err : Tokens.faint),
                ),
              ],
            ),
          ),
          const SizedBox(height: 6),
          TextField(controller: _caption, minLines: 3, maxLines: 8, decoration: fieldDecoration()),
          const SizedBox(height: 12),
          const Text('Como publicar', style: TextStyle(fontSize: 13, color: Tokens.dim)),
          RadioGroup<String>(
            groupValue: _trial,
            onChanged: (v) => setState(() => _trial = v ?? 'off'),
            child: const Column(
              children: [
                _Kind(value: 'off', title: 'Reel', detail: 'vai pros seus seguidores'),
                _Kind(
                  value: 'manual',
                  title: 'Reel de teste',
                  detail: 'só pra quem não te segue; você decide no app do Instagram se promove pro perfil',
                ),
                _Kind(
                  value: 'auto',
                  title: 'Reel de teste automático',
                  detail: 'o Instagram promove pro perfil se for bem',
                ),
              ],
            ),
          ),
          if (_trial == 'off')
            CheckboxListTile(
              value: _feed,
              onChanged: (v) => setState(() => _feed = v ?? true),
              controlAffinity: ListTileControlAffinity.leading,
              contentPadding: EdgeInsets.zero,
              dense: true,
              title: const Text('Também no grid do perfil', style: TextStyle(fontSize: 13.5)),
            ),
          if (notes.isNotEmpty)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 8),
              child: Text(notes.join(' '), style: const TextStyle(fontSize: 12.5, color: Tokens.faint, height: 1.5)),
            ),
          Wrap(
            spacing: 10,
            children: [
              FilledButton(onPressed: over || _sending ? null : _publish, child: const Text('Publicar no Instagram')),
              if (ig.published.isNotEmpty)
                OutlinedButton(
                  onPressed: () => setState(() {
                    _again = false;
                    _error = null;
                  }),
                  child: const Text('Cancelar'),
                ),
            ],
          ),
        ],
      ],
    );
  }
}

class _Kind extends StatelessWidget {
  const _Kind({required this.value, required this.title, required this.detail});
  final String value, title, detail;

  @override
  Widget build(BuildContext context) => RadioListTile<String>(
    value: value,
    dense: true,
    contentPadding: EdgeInsets.zero,
    title: Text.rich(
      TextSpan(
        style: const TextStyle(fontSize: 13.5, color: Tokens.dim),
        children: [
          TextSpan(
            text: title,
            style: const TextStyle(fontWeight: FontWeight.w600, color: Tokens.text),
          ),
          TextSpan(text: ' — $detail'),
        ],
      ),
    ),
  );
}

class _IgProgress extends StatelessWidget {
  const _IgProgress({required this.pct, this.step});
  final int pct;
  final String? step;

  @override
  Widget build(BuildContext context) => Column(
    crossAxisAlignment: CrossAxisAlignment.stretch,
    children: [
      Row(
        children: [
          Expanded(child: Text(step ?? 'Publicando no Instagram…', style: const TextStyle(fontSize: 13.5))),
          Text(
            '$pct%',
            style: const TextStyle(fontFamily: Tokens.mono, fontSize: 12.5, color: Tokens.dim),
          ),
        ],
      ),
      const SizedBox(height: 8),
      LinearProgressIndicator(value: pct / 100, minHeight: 6, borderRadius: BorderRadius.circular(3)),
    ],
  );
}

class _Posted extends StatelessWidget {
  const _Posted({required this.p, required this.onOpen});
  final InstagramStatePublishedItem p;
  final void Function(String url) onOpen;

  @override
  Widget build(BuildContext context) {
    final trial = p.trial != null && p.trial != 'off';
    final firstLine = (p.caption ?? '').split('\n').first;
    final sub = [
      if (p.publishedAt != null) 'Publicado em ${when(p.publishedAt)}',
      if (p.username != null) '@${p.username}',
    ].join(' · ');
    return Container(
      margin: const EdgeInsets.only(bottom: 10),
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: Tokens.panel2,
        border: Border.all(color: Tokens.border),
        borderRadius: BorderRadius.circular(12),
      ),
      child: Row(
        children: [
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  firstLine.isEmpty ? (p.mediaId ?? 'Reel') : firstLine,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(fontSize: 14.5, fontWeight: FontWeight.w600),
                ),
                const SizedBox(height: 8),
                Chip2(
                  trial ? (trialLabel[p.trial] ?? 'Reel de teste') : 'Reel publicado',
                  color: trial ? const Color(0xFFC4B5FD) : Tokens.ok,
                ),
                if (sub.isNotEmpty) ...[
                  const SizedBox(height: 6),
                  Text(sub, style: const TextStyle(fontSize: 12.5, color: Tokens.faint)),
                ],
              ],
            ),
          ),
          if (p.permalink != null)
            FilledButton(onPressed: () => onOpen(p.permalink!), child: const Text('Ver no Instagram')),
        ],
      ),
    );
  }
}
