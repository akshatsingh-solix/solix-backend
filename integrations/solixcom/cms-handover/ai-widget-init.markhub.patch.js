/*
 * MarkHub: the one change to wp-content/themes/vantage-child/js/ai-widget-init.js
 *
 * Where: inside loadAiAgentsWidget(), in the `config` object passed to window.AiAgentsWebWidget.init(config).
 * What:  add an `onAnalyticsEvent` callback next to the existing onClose and onSwitch callbacks.
 * Why:   the Jessica widget calls onAnalyticsEvent with an object such as
 *          { event: "ai_widget_dynamic_widget_started", event_name: "DYNAMIC_WIDGET_STARTED", event_timestamp: ... }
 *        when the chat is opened, started or closed. MarkHub's tag records it in the visitor's journey, together
 *        with the widget's user and session id (used to link nextlevel.ai's lead to the visitor).
 * Safe:  if the MarkHub tag is not on the page, or the visitor declined Analytics cookies, it does nothing.
 *        It does not touch before({ cf }), search mode or the form hand-off.
 *
 * ------------------------------------------------------------------------------------------------ BEFORE
 *
 *                     callbacks: {
 *                         onClose: () => { ... unchanged ... },
 *                         onSwitch: () => { ... unchanged ... },
 *                         // onExpand: () => { console.info("AI Widget Expanded"); },
 *                         // onComponentType: type => { console.info("type", type); },
 *                     }
 *
 * ------------------------------------------------------------------------------------------------ AFTER
 */

                    callbacks: {
                        onClose: () => { /* ... unchanged ... */ },
                        onSwitch: () => { /* ... unchanged ... */ },
                        // MarkHub: pass Jessica's open / start / close events to the visitor journey.
                        onAnalyticsEvent: (ev) => {
                            if (window.markhub && typeof window.markhub.jessicaEvent === "function") window.markhub.jessicaEvent(ev);
                        },
                        // onExpand: () => { console.info("AI Widget Expanded"); },
                        // onComponentType: type => { console.info("type", type); },
                    }

/*
 * ------------------------------------------------------------------------------------------------ CHECK
 * After clearing the WP Rocket cache, open any page with cookies accepted, open DevTools › Console and run:
 *     window.markhub && window.markhub.version
 * It prints the tag version (2.1.0 or later). Then open Jessica and send a message: DevTools › Network shows a
 * request to /api/track whose body contains "chat_open" and, a moment later, "chat_start".
 */
