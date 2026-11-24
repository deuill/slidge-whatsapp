package whatsapp

import (
	"reflect"
	"testing"

	"go.mau.fi/whatsmeow/proto/waE2E"
	"google.golang.org/protobuf/proto"
)

func TestGetInteractive(t *testing.T) {
	tests := []struct {
		name string
		msg  *waE2E.Message
		want Interactive
		ok   bool
	}{
		{
			name: "plain message",
			msg:  &waE2E.Message{Conversation: proto.String("hello")},
		},
		{
			name: "template with URL, call and quick reply buttons",
			msg: &waE2E.Message{TemplateMessage: &waE2E.TemplateMessage{
				HydratedTemplate: &waE2E.TemplateMessage_HydratedFourRowTemplate{
					Title: &waE2E.TemplateMessage_HydratedFourRowTemplate_HydratedTitleText{
						HydratedTitleText: "Your order is ready!",
					},
					HydratedContentText: proto.String("Hello,\n\nCome and pick up order *123*."),
					HydratedFooterText:  proto.String("Your shop"),
					HydratedButtons: []*waE2E.HydratedTemplateButton{
						{HydratedButton: &waE2E.HydratedTemplateButton_UrlButton{
							UrlButton: &waE2E.HydratedTemplateButton_HydratedURLButton{
								DisplayText: proto.String("I'm here"),
								URL:         proto.String("https://example.com/here"),
							},
						}},
						{HydratedButton: &waE2E.HydratedTemplateButton_CallButton{
							CallButton: &waE2E.HydratedTemplateButton_HydratedCallButton{
								DisplayText: proto.String("Call us"),
								PhoneNumber: proto.String("+33100000000"),
							},
						}},
						{HydratedButton: &waE2E.HydratedTemplateButton_QuickReplyButton{
							QuickReplyButton: &waE2E.HydratedTemplateButton_HydratedQuickReplyButton{
								DisplayText: proto.String("Stop"),
							},
						}},
					},
				},
			}},
			want: Interactive{
				Title:  "Your order is ready!",
				Body:   "Hello,\n\nCome and pick up order *123*.",
				Footer: "Your shop",
				Buttons: []InteractiveButton{
					{Text: "I'm here", URL: "https://example.com/here"},
					{Text: "Call us", Phone: "+33100000000"},
					{Text: "Stop"},
				},
			},
			ok: true,
		},
		{
			name: "four-row template without a title",
			msg: &waE2E.Message{TemplateMessage: &waE2E.TemplateMessage{
				Format: &waE2E.TemplateMessage_HydratedFourRowTemplate_{
					HydratedFourRowTemplate: &waE2E.TemplateMessage_HydratedFourRowTemplate{
						HydratedContentText: proto.String("Body"),
					},
				},
			}},
			want: Interactive{Body: "Body"},
			ok:   true,
		},
		{
			name: "buttons message",
			msg: &waE2E.Message{ButtonsMessage: &waE2E.ButtonsMessage{
				ContentText: proto.String("Confirm your appointment?"),
				FooterText:  proto.String("Clinic"),
				Buttons: []*waE2E.ButtonsMessage_Button{
					{ButtonText: &waE2E.ButtonsMessage_Button_ButtonText{DisplayText: proto.String("Yes")}},
					{ButtonText: &waE2E.ButtonsMessage_Button_ButtonText{DisplayText: proto.String("No")}},
				},
			}},
			want: Interactive{
				Body:    "Confirm your appointment?",
				Footer:  "Clinic",
				Buttons: []InteractiveButton{{Text: "Yes"}, {Text: "No"}},
			},
			ok: true,
		},
		{
			name: "interactive message",
			msg: &waE2E.Message{InteractiveMessage: &waE2E.InteractiveMessage{
				Header: &waE2E.InteractiveMessage_Header{Title: proto.String("Delivery")},
				Body:   &waE2E.InteractiveMessage_Body{Text: proto.String("Your parcel is on its way.")},
				Footer: &waE2E.InteractiveMessage_Footer{Text: proto.String("Carrier")},
			}},
			want: Interactive{Title: "Delivery", Body: "Your parcel is on its way.", Footer: "Carrier"},
			ok:   true,
		},
		{
			name: "list message",
			msg: &waE2E.Message{ListMessage: &waE2E.ListMessage{
				Title:       proto.String("Menu"),
				Description: proto.String("Pick one"),
				Sections: []*waE2E.ListMessage_Section{{
					Rows: []*waE2E.ListMessage_Row{{Title: proto.String("Pizza")}, {Title: proto.String("Pasta")}},
				}},
			}},
			want: Interactive{
				Title:   "Menu",
				Body:    "Pick one",
				Buttons: []InteractiveButton{{Text: "Pizza"}, {Text: "Pasta"}},
			},
			ok: true,
		},
		{
			name: "URL button without a label",
			msg: &waE2E.Message{TemplateMessage: &waE2E.TemplateMessage{
				HydratedTemplate: &waE2E.TemplateMessage_HydratedFourRowTemplate{
					HydratedContentText: proto.String("Body"),
					HydratedButtons: []*waE2E.HydratedTemplateButton{
						{HydratedButton: &waE2E.HydratedTemplateButton_UrlButton{
							UrlButton: &waE2E.HydratedTemplateButton_HydratedURLButton{URL: proto.String("https://example.com")},
						}},
					},
				},
			}},
			want: Interactive{Body: "Body", Buttons: []InteractiveButton{{URL: "https://example.com"}}},
			ok:   true,
		},
		{
			name: "empty template",
			msg:  &waE2E.Message{TemplateMessage: &waE2E.TemplateMessage{}},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, ok := getInteractive(tt.msg)
			if ok != tt.ok || !reflect.DeepEqual(got, tt.want) {
				t.Errorf("getInteractive() = %+v, %v, want %+v, %v", got, ok, tt.want, tt.ok)
			}
		})
	}
}

func TestGetUnsupportedLabel(t *testing.T) {
	tests := []struct {
		name string
		msg  *waE2E.Message
		want string
	}{
		{name: "nil", msg: nil, want: ""},
		{name: "empty", msg: &waE2E.Message{}, want: ""},
		{
			name: "contact card",
			msg:  &waE2E.Message{ContactMessage: &waE2E.ContactMessage{DisplayName: proto.String("Alice")}},
			want: "contact card",
		},
		{
			name: "contact card with context info",
			msg: &waE2E.Message{
				ContactMessage:     &waE2E.ContactMessage{},
				MessageContextInfo: &waE2E.MessageContextInfo{},
			},
			want: "contact card",
		},
		{
			name: "business message without text",
			msg:  &waE2E.Message{InteractiveMessage: &waE2E.InteractiveMessage{}},
			want: "business message",
		},
		{name: "context info only", msg: &waE2E.Message{MessageContextInfo: &waE2E.MessageContextInfo{}}, want: ""},
		{
			name: "sender key distribution",
			msg:  &waE2E.Message{SenderKeyDistributionMessage: &waE2E.SenderKeyDistributionMessage{}},
			want: "",
		},
		{
			name: "protocol message",
			msg: &waE2E.Message{ProtocolMessage: &waE2E.ProtocolMessage{
				Type: waE2E.ProtocolMessage_EPHEMERAL_SETTING.Enum(),
			}},
			want: "",
		},
		{name: "poll vote", msg: &waE2E.Message{PollUpdateMessage: &waE2E.PollUpdateMessage{}}, want: ""},
		{name: "pin", msg: &waE2E.Message{PinInChatMessage: &waE2E.PinInChatMessage{}}, want: ""},
		{name: "keep in chat", msg: &waE2E.Message{KeepInChatMessage: &waE2E.KeepInChatMessage{}}, want: ""},
		{
			name: "ephemeral wrapper",
			msg:  &waE2E.Message{EphemeralMessage: &waE2E.FutureProofMessage{}},
			want: "",
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := getUnsupportedLabel(tt.msg); got != tt.want {
				t.Errorf("getUnsupportedLabel() = %q, want %q", got, tt.want)
			}
		})
	}
}

// A field renamed in a whatsmeow update would silently drop out of the notice.
func TestUnsupportedKindsExist(t *testing.T) {
	var fields = (&waE2E.Message{}).ProtoReflect().Descriptor().Fields()
	for _, k := range unsupportedKinds {
		if fields.ByJSONName(k.field) == nil {
			t.Errorf("waE2E.Message has no field %q", k.field)
		}
	}
}
