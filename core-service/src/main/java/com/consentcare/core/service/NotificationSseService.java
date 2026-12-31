package com.consentcare.core.service;

import lombok.extern.slf4j.Slf4j;
import org.springframework.stereotype.Service;
import org.springframework.web.servlet.mvc.method.annotation.SseEmitter;

import java.io.IOException;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

@Service
@Slf4j
public class NotificationSseService {

    private static final int MAX_EMITTERS_PER_USER = 5;

    // Map of userId to active SSE emitter connections
    private final Map<Long, CopyOnWriteArrayList<SseEmitter>> emitters = new ConcurrentHashMap<>();
    private final ExecutorService sseDispatchExecutor = Executors.newFixedThreadPool(4, r -> {
        Thread t = new Thread(r, "sse-dispatch");
        t.setDaemon(true);
        return t;
    });

    public SseEmitter subscribe(Long userId) {
        // Emitter timeout set to 30 minutes
        SseEmitter emitter = new SseEmitter(30 * 60 * 1000L);
        CopyOnWriteArrayList<SseEmitter> list = emitters.computeIfAbsent(userId, k -> new CopyOnWriteArrayList<>());
        while (list.size() >= MAX_EMITTERS_PER_USER) {
            SseEmitter oldest = list.remove(0);
            try {
                oldest.complete();
            } catch (Exception ignored) {}
        }
        list.add(emitter);

        emitter.onCompletion(() -> removeEmitter(userId, emitter));
        emitter.onTimeout(() -> removeEmitter(userId, emitter));
        emitter.onError(e -> removeEmitter(userId, emitter));

        try {
            emitter.send(SseEmitter.event().name("CONNECT").data("Connected to ConsentCare real-time event stream"));
        } catch (IOException e) {
            removeEmitter(userId, emitter);
        }

        return emitter;
    }

    public void emitToUser(Long userId, String eventType, Object payload) {
        CopyOnWriteArrayList<SseEmitter> userEmitters = emitters.get(userId);
        if (userEmitters == null || userEmitters.isEmpty()) {
            return;
        }

        sseDispatchExecutor.submit(() -> {
            for (SseEmitter emitter : userEmitters) {
                try {
                    emitter.send(SseEmitter.event().name("notification").data(payload));
                    if (!"notification".equalsIgnoreCase(eventType)) {
                        emitter.send(SseEmitter.event().name(eventType).data(payload));
                    }
                } catch (Exception e) {
                    removeEmitter(userId, emitter);
                }
            }
        });
    }

    private void removeEmitter(Long userId, SseEmitter emitter) {
        CopyOnWriteArrayList<SseEmitter> list = emitters.get(userId);
        if (list != null) {
            list.remove(emitter);
            if (list.isEmpty()) {
                emitters.remove(userId);
            }
        }
    }
}

