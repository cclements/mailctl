/*
 * MailScripting.h
 *
 * Mail's scripting vocabulary, plus the one call Swift cannot make itself.
 *
 * Mail.h next to this file is generated from Mail.app's own dictionary:
 *
 *     sdef /System/Applications/Mail.app | sdp -fh --basename Mail
 *
 * Regenerate it when Mail's dictionary changes. Do not edit it by hand.
 */

#import <Foundation/Foundation.h>
#import <ScriptingBridge/ScriptingBridge.h>

#import "Mail.h"

NS_ASSUME_NONNULL_BEGIN

/// Make a new scripting object of `className` in `app`, with `properties` set.
///
/// ScriptingBridge builds the class for a scripting term at run time, so the
/// caller only learns it by asking the application. Objective-C can allocate
/// from a `Class` value; Swift cannot, because the initialiser is not marked
/// `required`. That is one of the two reasons this target exists.
///
/// The other is the return type. A freshly allocated scripting object is not
/// yet attached to anything in the application, and asking Swift to check its
/// type crashes the process: Swift's cast machinery sends `isKindOfClass:`,
/// the object forwards it, and the forwarding traps. Returning the type
/// Objective-C already knows means Swift never has to ask.
///
/// Returns nil when the application does not know that term.
SBObject<MailOutgoingMessage> *_Nullable MailCTLMakeOutgoingMessage(
    SBApplication *app,
    NSDictionary<NSString *, id> *properties);

/// Make one recipient of `className` ("to recipient", "cc recipient" or
/// "bcc recipient") addressed to `address`.
SBObject<MailRecipient> *_Nullable MailCTLMakeRecipient(SBApplication *app,
                                                        NSString *className,
                                                        NSString *address);

/// Start recording every Apple Event error Mail returns to `app`, or to any
/// object reached through it.
///
/// `lastError` cannot do this. It belongs to the object that sent the event,
/// and MailCTL never sends a change from the application object: a flag is
/// set on a message, a draft is added through an element array. Measured on
/// 2026-09-22: an error on an account (-1719), a mailbox (-1728) or a message
/// (-1728) left the application's `lastError` empty, and an error from an
/// element array was kept nowhere. A delegate on the application hears every
/// one of them, and hears nothing when an event succeeds.
///
/// The delegate returns nil for a failed event, which is the value
/// ScriptingBridge returns without one, so nothing else changes.
void MailCTLRecordEventErrors(SBApplication *app);

/// The code of the first Apple Event error recorded on `app` since the last
/// call, or 0 when there is none. Each call starts the record again.
///
/// Read here rather than in Swift. ScriptingBridge can hand back an error
/// object that Swift cannot inspect without sending it `isKindOfClass:`, which
/// crashed the host the first time a draft was created.
NSInteger MailCTLTakeEventError(SBApplication *app);

/// Save a scripting object: Mail's Standard Suite `save`, which is what turns a
/// new outgoing message into a draft.
///
/// Swift can call `save(in:as:)` but cannot name its second argument: the file
/// format is a C enum whose one constant Swift does not import. Objective-C
/// names it without trouble.
void MailCTLSaveScriptingObject(SBObject<MailOutgoingMessage> *message);

/// The account with Mail's own id `identifier`, as a reference. Nothing is sent
/// to Mail until a property of the result is read, and an id Mail does not know
/// reads as nil.
///
/// These return Mail's own types for the same reason as the functions above:
/// Swift never has to ask a ScriptingBridge object what it is.
SBObject<MailAccount> *_Nullable MailCTLAccountWithID(SBElementArray *accounts, NSString *identifier);

/// Mail's own id for `account`. Swift reads `id` as the number a message has.
NSString *_Nullable MailCTLAccountID(SBObject<MailAccount> *_Nullable account);

/// The mailbox called `name` among `mailboxes`. Mail accepts a full path here,
/// such as "[Gmail]/All Mail", and not the short name it shows for it.
SBObject<MailMailbox> *_Nullable MailCTLMailboxNamed(SBElementArray *mailboxes, NSString *name);

/// The message Mail numbers `identifier`: `message id <identifier>`.
SBObject<MailMessage> *_Nullable MailCTLMessageWithID(SBElementArray *messages, NSInteger identifier);

/// Mail's `id` for every message in `messages` that matches `predicate`, read
/// in one Apple Event rather than one per message.
NSArray<NSNumber *> *MailCTLMessageIDsMatching(SBElementArray *messages, NSPredicate *predicate);

/// Mail's `reply` command: a new outgoing message answering `message`, with
/// the subject, recipients and threading headers Mail itself writes. Never
/// opens a window and never sends.
SBObject<MailOutgoingMessage> *_Nullable MailCTLReply(SBObject<MailMessage> *message, BOOL replyToAll);

/// Mail's `forward` command, the same way. Mail carries the original's
/// attachments into the new message.
SBObject<MailOutgoingMessage> *_Nullable MailCTLForward(SBObject<MailMessage> *message);

/// Set the whole text of an outgoing message.
///
/// A reply or forward Mail makes without a window has no text at all: Mail
/// writes the quoted original only into a compose window. So the client builds
/// the quote and it goes in here. Measured on 2026-09-26 (macOS 27.0): any
/// change to a forward's content, this or inserting a paragraph, drops the
/// attachments Mail carried into it, so the client stages those as well.
void MailCTLSetContent(SBObject<MailOutgoingMessage> *message, NSString *text);

/// Remove every recipient in `recipients` whose address, lowercased, is in
/// `addresses`. Returns the addresses removed.
NSArray<NSString *> *MailCTLRemoveRecipients(SBElementArray *recipients, NSSet<NSString *> *addresses);

/// Attach the file at `url` to the end of an outgoing message: Mail's
/// `make new attachment with properties {file name: ...}`. Mail reads the file
/// itself, so the file has to stay where it is until the draft is saved.
void MailCTLAttachFile(SBApplication *app, SBObject<MailOutgoingMessage> *message, NSURL *url);

/// How many files an outgoing message has attached right now.
NSInteger MailCTLAttachmentCount(SBObject<MailOutgoingMessage> *message);

/// Close an outgoing message Mail is holding open. With `saving` true Mail
/// writes it to Drafts one last time; with false it throws away what was never
/// saved. Swift cannot name `MailSaveOptions`, for the same reason as above.
void MailCTLCloseOutgoing(SBObject<MailOutgoingMessage> *message, BOOL saving);

/// The address of every recipient in `recipients`, in one Apple Event.
NSArray<NSString *> *MailCTLAddresses(SBElementArray *recipients);

/// The `name` of every element in `items`, in one Apple Event: attachments,
/// rules, mailboxes.
NSArray<NSString *> *MailCTLNames(SBElementArray *items);

/// Make a new mailbox called `name`, not yet attached to anything. Add it to an
/// account's `mailboxes`, or to the application's for On My Mac.
SBObject<MailMailbox> *_Nullable MailCTLMakeMailbox(SBApplication *app, NSString *name);

NS_ASSUME_NONNULL_END
